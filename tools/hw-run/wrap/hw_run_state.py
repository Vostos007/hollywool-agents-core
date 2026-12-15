#!/usr/bin/env python3
"""Журнал исходов заданий hw-run (общий мотор, tools/hw-run/wrap): record и health.

Один исход — один файл: `<каталог состояния>/hw-run/wrap/<job>.outcome.json`,
полный текст пишется во временный файл рядом и публикуется `os.link` (атомарно;
O_CREAT-гонки нет), файл 0600, каталог wrap 0700. Общего изменяемого файла со
счётчиком нет: серия подряд неудач считается при чтении из файлов исходов, только
свой владелец (<оболочка>:<сессия>, ADR 0005) и окно 24 часа — одинаково в record
и health. Повторный record того же задания возвращает уже записанное, без ошибки.

Выбор пары агент/модель живёт в самом `hw-run` (`hw-run suggest`, `hw-run stats`);
плагин его не зовёт, только показывает в подсказках. Агент в record проверяется
по шаблону `^[a-z0-9._-]{1,64}$` и по roster (`HW_RUN_ROSTER`, иначе `roster.yaml`
рядом с исполняемым `hw-run`). Значения переменных сессии не печатаются.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import yaml  # noqa: E402 — PyYAML есть у системного python3
import hw_run_view as view  # noqa: E402 — модуль-сосед: redact, check_job_id, wrap-каталог

AGENT_RE = re.compile(r"[a-z0-9._-]{1,64}")
HEALTH_WINDOW_H = 24
STREAK_HINT_MIN = 2
# Тип задачи для подсказки `hw-run suggest --task-type`: только значение из
# request.json (C6); нет валидного — подсказки нет.
_TASK_TYPES = frozenset({"code", "large", "check", "review"})


class StateError(view.ViewError):
    """Безопасная ошибка состояния: печатается как есть, без путей и env."""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# --- roster ----------------------------------------------------------------------


def roster_path() -> Path:
    env = os.environ.get("HW_RUN_ROSTER")
    if env:
        return Path(env)
    which = shutil.which("hw-run")
    if not which:
        raise StateError("hw-run не найден в PATH и HW_RUN_ROSTER не задан")
    return Path(which).resolve().parent.parent / "roster.yaml"


def load_roster() -> dict[str, dict]:
    try:
        data = yaml.safe_load(roster_path().read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        raise StateError("roster недоступен") from None
    entries = {
        entry["id"]: entry
        for entry in (data or {}).get("models") or []
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }
    if not entries:
        raise StateError("roster без агентов")
    return entries


# --- журнал исходов ----------------------------------------------------------------


def _valid_agent(agent: object, roster: dict[str, dict]) -> bool:
    return (isinstance(agent, str) and AGENT_RE.fullmatch(agent) is not None
            and agent in roster)


def _write_outcome(wrap: Path, job: str, payload: dict) -> bool:
    """Полный исход пишется во временный файл рядом, затем os.link публикует его
    атомарно (C5): проигравший гонку читает готовый файл, а не пустой. True —
    записан этот вызов; False — исход уже был. Файл 0600."""
    tmp_name = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".outcome-", dir=wrap)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
    except OSError:
        if tmp_name:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
        raise StateError("не удалось записать исход задания") from None
    try:
        os.link(tmp_name, wrap / (job + ".outcome.json"))
        return True
    except FileExistsError:
        return False
    except OSError:
        raise StateError("не удалось записать исход задания") from None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)


def _outcome_record(job: str, roster: dict[str, dict]) -> dict:
    """Поля исхода из задания: категория от классификатора, агент из result.json
    или request.json (проверка по шаблону и roster до записи), модель из request."""
    import hw_run_classify  # noqa: PLC0415 — модуль-сосед, нужен только record

    outcome = hw_run_classify.classify(job)
    agent = outcome.get("agent")
    if not _valid_agent(agent, roster):
        agent = view._request_safe_fields(job).get("agent")
    if not _valid_agent(agent, roster):
        raise StateError("в задании нет агента из roster") from None
    model = view._request_safe_fields(job).get("model")
    if not (isinstance(model, str) and view._MODEL_RE.fullmatch(model)):
        model = None  # C9: модель печатается только по своей регулярке
    fields = view._session_fields()
    fields["owner"] = (view._trusted(view._request_safe_fields(job).get("owner"), view._OWNER_RE)
                       or view._record_owner(view._wrap_meta(job)) or fields["owner"])
    return {
        "agent": agent,
        "model": model,
        "category": outcome.get("category"),
        "detail": outcome.get("detail"),
        "until": outcome.get("until"),
        "at": _now(),
        **fields,
    }


def _entries(wrap: Path) -> list[tuple[datetime, int, str, dict]]:
    """Все читаемые исходы: (время для окна, момент записи ns для порядка, job_id,
    поля). Имя файла должно быть `<job>.outcome.json` с корректным job_id; окно
    считается по полю `at`, иначе по mtime; порядок записи — по mtime с наносекундами,
    потому что ISO-время с точностью до секунды у одновременных заданий совпадает."""
    out = []
    suffix = ".outcome.json"
    for path in wrap.iterdir():
        if not path.name.endswith(suffix):
            continue
        job = path.name[: -len(suffix)]
        if view.JOB_ID_RE.fullmatch(job) is None:
            continue
        try:
            ns = path.stat().st_mtime_ns
        except OSError:
            continue
        outcome = view.read_outcome(job)
        if outcome is None:
            continue
        raw = outcome.get("at")
        moment = None
        if isinstance(raw, str):
            try:
                moment = datetime.fromisoformat(raw)
            except ValueError:
                moment = None
        if moment is None:
            moment = datetime.fromtimestamp(ns / 1_000_000_000)
        out.append((moment, ns, job, outcome))
    return out


def _streak(entries: list[tuple[datetime, int, str, dict]], agent: object,
            model: object, owner: object, *, now: datetime | None = None) -> int:
    """Серия подряд неудач этой пары агент/модель, считая от последнего исхода;
    удачный исход серию обрывает, отменённый пропускается. Серия считается одинаково
    в record и health: только свой владелец (owner записи, для старой записи —
    claude:<claude_session_id>) и только исходы за последние 24 часа
    (более старые пропускаются)."""
    if owner is None:
        return 0
    if now is None:
        now = datetime.now()
    window = timedelta(hours=HEALTH_WINDOW_H)
    mine = [item for item in entries
            if item[3].get("agent") == agent and item[3].get("model") == model
            and view._record_owner(item[3]) == owner]
    mine.sort(key=lambda item: item[1])
    streak = 0
    for moment, _, _, outcome in reversed(mine):
        if now - moment > window:
            continue
        if outcome.get("category") == "ok":
            break
        if outcome.get("category") == "cancelled":
            continue
        streak += 1
    return streak


def _hint(job: str, streak: int) -> str | None:
    task_type = view._request_safe_fields(job).get("task_type")
    if task_type not in _TASK_TYPES:
        return None
    return f"смени пару: hw-run suggest --task-type {task_type} --returns {streak}"


def cmd_record(args) -> int:
    job = view.check_job_id(args.job)
    wrap = view._wrap_dir()
    recorded = view.read_outcome(job)
    if recorded is None:
        fresh = _outcome_record(job, load_roster())
        if not _write_outcome(wrap, job, fresh):
            recorded = view.read_outcome(job)
            if recorded is None:
                raise StateError("исход задания уже записан, но файл не читается")
        else:
            recorded = fresh
    agent = recorded.get("agent")
    if not (isinstance(agent, str) and AGENT_RE.fullmatch(agent)):
        agent = None  # повторный record — та же проверка формата, иначе null
    model = recorded.get("model")
    if not (isinstance(model, str) and view._MODEL_RE.fullmatch(model)):
        model = None
    entries = _entries(wrap)
    streak = _streak(entries, agent, model, view._record_owner(recorded))
    out = {"agent": agent, "model": view._trusted(model, view._MODEL_RE)}
    out.update({key: recorded.get(key) for key in ("category", "detail", "until", "at")})
    out["streak"] = streak
    if recorded.get("category") != "cancelled" and streak >= STREAK_HINT_MIN:
        hint = _hint(job, streak)
        if hint:
            out["подсказка"] = hint
    view._print(out)
    return 0


def cmd_health(args) -> int:  # noqa: ARG001 — сигнатура единая с остальными командами
    my = view._current_owner()
    wrap = view._wrap_dir()
    now = datetime.now()
    window = timedelta(hours=HEALTH_WINDOW_H)
    mine: dict[tuple[object, object], list] = {}
    limits: list[dict] = []
    for moment, ns, job, outcome in _entries(wrap):
        if (view._trusted(outcome.get("agent"), view._AGENT_OUT_RE) is None
                or outcome.get("model") is not None and view._trusted(outcome.get("model"), view._MODEL_RE) is None):
            continue
        if now - moment > window:
            continue
        category = outcome.get("category")
        if isinstance(category, str) and category.startswith("limit_"):
            limits.append({
                "job_id": job,
                "agent": outcome.get("agent"),
                "model": view._trusted(outcome.get("model"), view._MODEL_RE),
                "category": category,
                "detail": outcome.get("detail"),
                "since": outcome.get("at"),
                "until": outcome.get("until"),
            })
        if my is None or view._record_owner(outcome) != my:
            continue
        mine.setdefault((outcome.get("agent"), outcome.get("model")), []).append(
            (moment, ns, job, outcome))
    rows = []
    for (agent, model), items in mine.items():
        items.sort(key=lambda item: item[1])
        streak = _streak(items, agent, model, my)
        last_job, last = items[-1][2], items[-1][3]
        row = {
            "agent": agent,
            "model": view._trusted(model, view._MODEL_RE),
            "streak": streak,
            "category": last.get("category"),
            "at": last.get("at"),
            "until": last.get("until"),
        }
        if last.get("category") != "cancelled" and streak >= STREAK_HINT_MIN:
            hint = _hint(last_job, streak)
            if hint:
                row["подсказка"] = hint
        rows.append(row)
    rows.sort(key=lambda row: row["streak"], reverse=True)
    view._print({"window_hours": HEALTH_WINDOW_H, "series": rows,
                 "machine_limits": limits})
    return 0


# --- CLI -------------------------------------------------------------------------


def build_parser() -> "view._QuietParser":
    parser = view._QuietParser(description="Журнал исходов заданий hw-run")
    sub = parser.add_subparsers(dest="cmd", required=True)
    record = sub.add_parser("record")
    record.add_argument("job")
    sub.add_parser("health")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {
        "record": cmd_record,
        "health": cmd_health,
    }
    try:
        return handlers[args.cmd](args)
    except view.ViewError as error:
        view._print({"error": str(error)})
        return 2


if __name__ == "__main__":
    sys.exit(main())
