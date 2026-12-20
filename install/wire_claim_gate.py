"""Идемпотентный установщик гейта раздачи по заявке для Claude, Codex и AGY.

Подключает `hooks/claim_dispatch_gate.py` (PreToolUse, инцидент 10.12) в:
- Claude Code: `~/.claude/settings.json` (`hooks.PreToolUse`, matcher `Agent|Task|SendMessage|Workflow`)
- Codex:       `~/.codex/hooks.json` (`hooks.PreToolUse`, группа без matcher)
- AGY:         `~/.gemini/config/hooks.json` (`hollywool-claim-gate.PreToolUse`, matcher `*`)

Раунд 3 PR #796: matcher БЕЗ Bash — раздачу через `hw-run task` (Bash) проверяет
сам hw-run, хук оболочку не парсит.

Раунд 5 (откат по метке): каждая установка вписывает в команду своей записи
уникальную метку `HW_CLAIM_GATE_INSTALL=<hex>` и сохраняет точную команду в файле
состояния рядом с настройками (`.<имя>.claim-gate-state`). `--restore` снимает
ровно ту запись, чья команда равна записанной; ноль или больше одной такой записи —
отказ без изменений. Чужие записи (без метки или с другой меткой), в том числе
копии гейта, не трогаются никогда. Группа удаляется, только если её создал
установщик и в ней ничего не осталось; файл — только если его не было до установки
и после снятия он пуст. Прежняя эвристика по составу соседних групп убрана: она
ошибалась (ревью раунда 4: отказ при точном совпадении и снятие чужой копии).
Запись идёт в ЦЕЛЬ симлинка (сам симлинк не заменяется), атомарно через
`mkstemp` + `fchmod` + `os.replace`. Поддерживает `--restore` и `--home`.
Живые настройки руками не правятся — только этим установщиком.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path

AGENTS_LINK = "$HOME/.config/hollywool-agents/home"
AGY_GROUP = "hollywool-claim-gate"
# все инструменты раздачи Claude Code: новый субагент, задача, досылка уже запущенному, сценарий
CLAUDE_MATCHER = "Agent|Task|SendMessage|Workflow"
HOOK_REL = "hooks/claim_dispatch_gate.py"


def _cmd(agy: bool = False) -> str:
    env_prefix = "HW_HOOK_FORMAT=antigravity " if agy else ""
    # agy 1.5.28 считает `{}` без decision отказом (PR #799): без скрипта — явный allow
    fallback_out = 'printf "%s\\n" "{\\"decision\\":\\"allow\\"}"; ' if agy else ""
    return (
        f'{env_prefix}sh -c \'f="$1"; [ -f "$f" ] || {{ {fallback_out}exit 0; }}; '
        f'exec python3 "$f"\' hw-hook "{AGENTS_LINK}/{HOOK_REL}"'
    )


CLAUDE_CODEX_CMD = _cmd(agy=False)
AGY_CMD = _cmd(agy=True)
MARK_RE = re.compile(r"HW_CLAIM_GATE_INSTALL=[0-9a-f]{24} ")


def _load(path: Path) -> dict:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8") or "{}")


def _real_target(path: Path) -> Path:
    """Запись через симлинк идёт в его цель: os.replace не должен заменять сам
    симлинк обычным файлом (ревью PR #796, п.9)."""
    try:
        return Path(os.path.realpath(path))
    except OSError:
        return path


def _state_path(real: Path) -> Path:
    return real.parent / f".{real.name}.claim-gate-state"


def _atomic_write_bytes(real: Path, data: bytes, mode: int) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=real.parent, prefix=f".{real.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, real)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _save(path: Path, data: dict) -> None:
    real = _real_target(path)
    real.parent.mkdir(parents=True, exist_ok=True)
    orig_mode = stat.S_IMODE(real.stat().st_mode) if real.exists() else 0o600
    payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(real, payload, orig_mode)


def _read_state(real: Path) -> dict | None:
    try:
        state = json.loads(_state_path(real).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    command = state.get("command") if isinstance(state, dict) else None
    if not isinstance(command, str) or not MARK_RE.match(command):
        return None
    return state


def _write_state(real: Path, state: dict) -> None:
    real.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(_state_path(real), (json.dumps(state) + "\n").encode("utf-8"), 0o600)


def _drop_state(real: Path) -> None:
    _state_path(real).unlink(missing_ok=True)


def _hooks(group) -> list:
    hooks = group.get("hooks") if isinstance(group, dict) else None
    return hooks if isinstance(hooks, list) else []


def _container(data: dict, key: str) -> list | None:
    holder = data.get(key)
    groups = holder.get("PreToolUse") if isinstance(holder, dict) else None
    return groups if isinstance(groups, list) else None


def is_managed(command) -> bool:
    """Команда — помеченная запись этого установщика (метка + одна из команд гейта)."""
    return (isinstance(command, str) and bool(MARK_RE.match(command))
            and command[MARK_RE.match(command).end():] in (CLAUDE_CODEX_CMD, AGY_CMD))


def _count_command(groups: list, command: str) -> int:
    return sum(1 for g in groups for h in _hooks(g) if isinstance(h, dict) and h.get("command") == command)


def _has_gate(groups: list, base: str) -> bool:
    """Есть копия этой команды гейта: без метки или с меткой любой установки
    (файл состояния мог пропасть — ревью #796, раунд 6)."""
    for g in groups:
        for h in _hooks(g):
            command = h.get("command") if isinstance(h, dict) else None
            if command == base or (is_managed(command) and command[MARK_RE.match(command).end():] == base):
                return True
    return False


def _install(path: Path, *, key: str, matcher: str | None, base: str) -> str:
    real = _real_target(path)
    data = _load(path)
    state = _read_state(real)
    groups = _container(data, key) or []
    if state and _count_command(groups, state["command"]) >= 1:
        return "уже стоит"
    holder = data.setdefault(key, {})
    groups = holder.setdefault("PreToolUse", [])
    if matcher is None:
        target = groups[0] if groups and isinstance(groups[0], dict) and "matcher" not in groups[0] else None
    else:
        target = next((g for g in groups if isinstance(g, dict) and g.get("matcher") == matcher), None)
    # Codex: любая группа без matcher действует на все инструменты — копия в любой из них
    # уже стоит (ревью #796, заметка); Claude: только группа с нужным matcher
    same = [g for g in groups if isinstance(g, dict) and "matcher" not in g] if matcher is None else [target]
    if target is not None and _has_gate([target], base) or matcher is None and _has_gate(same, base):
        return "уже стоит"  # копия в целевой группе (без метки или без состояния): не дублируем и не снимаем
    command = f"HW_CLAIM_GATE_INSTALL={secrets.token_hex(12)} {base}"
    entry = {"type": "command", "command": command, "timeout": 5}
    created = target is None
    if created:
        target = {"hooks": []} if matcher is None else {"matcher": matcher, "hooks": []}
        groups.append(target)
    target.setdefault("hooks", []).append(entry)
    # состояние пишется ДО настроек: при сбое между ними restore найдёт ноль записей и откажет
    _write_state(real, {"version": 5, "command": command, "group_created": created,
                        "file_existed": real.is_file()})
    _save(path, data)
    return "поставлено"


def _restore(path: Path, *, key: str, base: str) -> str:
    real = _real_target(path)
    data = _load(path)
    groups = _container(data, key)
    state = _read_state(real)
    if state is None:
        if groups and _has_gate(groups, base):
            return "не подтверждено"  # копия гейта без состояния установки: чья — неизвестно
        return "нет записи"
    if groups is None:
        return "не подтверждено"
    command = state["command"]
    found = _count_command(groups, command)
    if found == 0:
        return "не подтверждено"
    if found > 1:
        return "неоднозначно"
    new_groups = []
    for g in groups:
        hooks = _hooks(g)
        if not any(isinstance(h, dict) and h.get("command") == command for h in hooks):
            new_groups.append(g)
            continue
        kept = [h for h in hooks if not (isinstance(h, dict) and h.get("command") == command)]
        # пустая группа без иных полей ничего не делает: её удаляем, только если её создал установщик
        if kept or not state.get("group_created") or set(g) - {"matcher", "hooks"}:
            new_groups.append({**g, "hooks": kept})
    holder = data[key]
    if new_groups:
        holder["PreToolUse"] = new_groups
    else:
        holder.pop("PreToolUse", None)
    if not holder:
        data.pop(key, None)
    if not data and not state.get("file_existed"):
        real.unlink(missing_ok=True)
    else:
        _save(path, data)
    _drop_state(real)
    return "снято"


def wire_claude(path: Path, restore: bool = False) -> str:
    # раунд 3, решение B: Bash из матчера убран — раздачу через hw-run проверяет сам hw-run
    if restore:
        return _restore(path, key="hooks", base=CLAUDE_CODEX_CMD)
    return _install(path, key="hooks", matcher=CLAUDE_MATCHER, base=CLAUDE_CODEX_CMD)


def wire_codex(path: Path, restore: bool = False) -> str:
    if restore:
        return _restore(path, key="hooks", base=CLAUDE_CODEX_CMD)
    return _install(path, key="hooks", matcher=None, base=CLAUDE_CODEX_CMD)


def wire_agy(path: Path, restore: bool = False) -> str:
    if restore:
        return _restore(path, key=AGY_GROUP, base=AGY_CMD)
    return _install(path, key=AGY_GROUP, matcher="*", base=AGY_CMD)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Установить/снять гейт раздачи по заявке hw-board.")
    ap.add_argument("--restore", action="store_true", help="Снять только хуки этого установщика.")
    ap.add_argument("--home", type=Path, default=Path.home(), help="Домашний каталог.")
    args = ap.parse_args(argv)

    claude_path = args.home / ".claude" / "settings.json"
    codex_path = args.home / ".codex" / "hooks.json"
    agy_path = args.home / ".gemini" / "config" / "hooks.json"

    results = [wire_claude(claude_path, restore=args.restore),
               wire_codex(codex_path, restore=args.restore),
               wire_agy(agy_path, restore=args.restore)]
    for name, path, result in zip(("claude", "codex ", "agy   "),
                                   (claude_path, codex_path, agy_path), results):
        print(f"{name} ({path}): {result}")
    return 1 if any(result in ("неоднозначно", "не подтверждено") for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
