"""Реестр моделей: строгий парсер фактического roster.yaml + проверка назначения полосы.

Формат (по живому файлу репозитория, L19): models: список записей с ключами
id / can: [worker|reviewer|orchestrator] / cost: cheap|mid|expensive|paid и опциональными
note / deprecated / available / priority: {worker: N, reviewer: N}. Ключи default_worker /
default_reviewer запрещены (наряд agents-model-dossier: нет умолчаний, только приоритеты).
Жёсткие списки - решение владельца (круг 3):
glm-flash, luna - НИКОГДА не проверяющие; sol, opus, fable, astra - НИКОГДА
не рабочие лошади. Назначение против реестра: полоса не поднимается (код 1)."""
from __future__ import annotations

from pathlib import Path

ROLES = ("worker", "reviewer", "orchestrator")
COSTS = ("cheap", "mid", "expensive", "paid", "free")  # paid — за токены, не подписка (владелец 14.09); free — OpenCode Zen (владелец 17.09)


class RosterError(RuntimeError):
    pass


def _parse_inline_list(text: str) -> list[str]:
    inner = text.strip()
    if not (inner.startswith("[") and inner.endswith("]")):
        raise RosterError(f"ожидался список в квадратных скобках, получено: {text!r}")
    items = [x.strip() for x in inner[1:-1].split(",") if x.strip()]
    for item in items:
        if "#" in item:
            raise RosterError(f"комментарий внутри списка не поддерживается: {item!r}")
    return items


def _parse_inline_map(text: str) -> dict:
    inner = text.strip()
    if not (inner.startswith("{") and inner.endswith("}")):
        raise RosterError(f"ожидался словарь в фигурных скобках, получено: {text!r}")
    out: dict = {}
    for pair in inner[1:-1].split(","):
        pair = pair.strip()
        if not pair:
            continue
        if "#" in pair:
            raise RosterError(f"комментарий внутри словаря не поддерживается: {pair!r}")
        key, sep, value = pair.partition(":")
        if not sep:
            raise RosterError(f"ожидалась пара ключ: значение, получено: {pair!r}")
        key = key.strip()
        if key in out:
            raise RosterError(f"дубликат ключа {key} в словаре {text!r}")
        try:
            out[key] = int(value.strip())
        except ValueError:
            out[key] = value.strip()
    return out


def _scalar(text: str):
    inner = text.strip()
    if inner.startswith("[") and inner.endswith("]"):
        return _parse_inline_list(inner)
    if inner.startswith("{") and inner.endswith("}"):
        return _parse_inline_map(inner)
    if (inner.startswith('"') and inner.endswith('"')) or (inner.startswith("'") and inner.endswith("'")):
        return inner[1:-1]
    if inner in ("true", "false"):
        return inner == "true"
    return inner


def _strip_comment(line: str) -> str:
    out = []
    quote = None
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out).rstrip()  # отступы слева сохраняются: по ним парсятся уровни записей


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parse_nested(rows: list[tuple[int, str]]) -> dict:
    """Вложенный блок записи (hw_run:) -> словарь. rows - (номер строки, строка с отступом);
    ключ с пустым значением открывает следующий уровень, остальное - те же скаляры и inline-списки."""
    out: dict = {}
    base = _indent(rows[0][1])
    index = 0
    while index < len(rows):
        n, line = rows[index]
        if _indent(line) != base:
            raise RosterError(f"строка {n}: неожиданный отступ во вложенном блоке: {line!r}")
        key, _, value = line.strip().partition(":")
        key = key.strip()
        if key in out:
            raise RosterError(f"строка {n}: дубликат ключа {key}")
        index += 1
        if value.strip():
            out[key] = _scalar(value)
            continue
        child = []
        while index < len(rows) and _indent(rows[index][1]) > base:
            child.append(rows[index])
            index += 1
        if not child:
            raise RosterError(f"строка {n}: ключ {key} без значения и без вложенных строк")
        out[key] = _parse_nested(child)
    return out


def parse_roster(text: str) -> dict:
    models: list[dict] = []
    current: dict | None = None
    lines = [(n, _strip_comment(raw), raw) for n, raw in enumerate(text.splitlines(), 1)]
    lines = [item for item in lines if item[1]]
    index = 0
    while index < len(lines):
        n, line, raw = lines[index]
        index += 1
        if line == "models:":
            continue
        if line in ("scoring:", "hw_run_aliases:", "hermes:"):
            # Настройки hw-run (tools/hw-run/hw_scores.py, spend_cap.py): отдельный верхнеуровневый
            # блок; форма проверяется самим hw-run при загрузке, здесь он пропускается.
            has_nested = False
            while index < len(lines) and _indent(lines[index][1]) > 0:
                has_nested = True
                index += 1
            if not has_nested:
                raise RosterError(f"строка {n}: блок {line[:-1]} без вложенных строк")
            continue
        if line.startswith("  - "):
            current = {}
            models.append(current)
            line = line[4:]
        elif not (line.startswith("    ") and not line.startswith("     ") and current is not None):
            raise RosterError(f"строка {n}: вне записи модели: {raw!r}")
        key, _, value = line.strip().partition(":")
        key = key.strip()
        if key in current:  # P2 круга 4: дубликат ключа - ошибка
            raise RosterError(f"строка {n}: дубликат ключа {key}")
        if value.strip():
            current[key] = _scalar(value)
            continue
        nested = []  # пустое значение + строки глубже ключа: вложенный блок (hw_run:)
        while index < len(lines) and _indent(lines[index][1]) > 4:
            nested.append((lines[index][0], lines[index][1]))
            index += 1
        current[key] = _parse_nested(nested) if nested else _scalar(value)
    ALLOWED = {
        "id", "can", "cost", "note", "deprecated", "available",
        "priority",  # наряд agents-model-dossier: приоритет роли вместо default_*
        # Запуск панели (наряд agents-brief-template-and-dynamic-models, 21.09):
        # меню запуска — данные реестра, orchestration/launch_menu.LAUNCH — вид этого файла.
        "launch", "proof", "effort_flag",
        # Запуск через hw-run (tools/hw-run): отдельно от панелей, вложенный блок; форма блока
        # проверяется самим hw-run до запуска (cli, models, efforts, default_*).
        "hw_run",
        "worker_kinds",  # виды работы hw-run, где модель без роли worker всё же воркер (22.12.2026)
    }  # P2 круга 4: allowlist
    seen = set()
    for m in models:
        for forbidden in ("default_worker", "default_reviewer"):
            if forbidden in m:
                raise RosterError(f"{forbidden} is forbidden: use priority")
        unknown = set(m) - ALLOWED
        if unknown:
            raise RosterError(f"неизвестные ключи {sorted(unknown)}: {m}")
        for key in ("id", "can", "cost"):
            if key not in m:
                raise RosterError(f"запись без ключа {key}: {m}")
        if not isinstance(m["id"], str) or not m["id"]:
            raise RosterError(f"id не строка: {m}")
        if m["id"] in seen:
            raise RosterError(f"дубликат id: {m['id']}")
        seen.add(m["id"])
        if not isinstance(m["can"], list) or not m["can"] or any(r not in ROLES for r in m["can"]):
            raise RosterError(f"can должен быть непустым списком из {ROLES}: {m}")
        if "worker_kinds" in m and (not isinstance(m["worker_kinds"], list) or not m["worker_kinds"]
                                    or any(not isinstance(k, str) or not k for k in m["worker_kinds"])):
            raise RosterError(f"worker_kinds должен быть непустым списком видов работы: {m['id']}")
        if m["cost"] not in COSTS:
            raise RosterError(f"cost вне {COSTS}: {m}")
        if "note" in m and not isinstance(m["note"], str):
            raise RosterError(f"note должен быть строкой: {m}")
        if "hw_run" in m and not isinstance(m["hw_run"], dict):
            raise RosterError(f"hw_run должен быть блоком ключей: {m['id']}")
        if "priority" in m:
            pr = m["priority"]
            if not isinstance(pr, dict) or not pr:
                raise RosterError(f"priority должен быть непустым словарём ролей: {m}")
            for role, value in pr.items():
                if role not in ROLES:
                    raise RosterError(f"priority: неизвестная роль {role}: {m}")
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    raise RosterError(f"priority.{role} должен быть целым >= 1: {m}")
        for flag in ("deprecated", "available"):  # P2 круга 4: только булевы, quoted-строки - ошибка
            if flag in m and not isinstance(m[flag], bool):
                raise RosterError(f"{flag} должен быть bool (true/false), получено: {m[flag]!r}")
    return {"models": models}


def load_roster(path: Path) -> dict:
    return parse_roster(Path(path).read_text(encoding="utf-8"))
