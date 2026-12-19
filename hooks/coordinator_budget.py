#!/usr/bin/env python3
"""PreToolUse: бюджет инструментов координатора (наряд tokens-agents-1010, М7).

Зачем. Каталог за 14 дней: на «статус» и «проверь» координатор отвечал сам
через Bash/Read, хотя в плане М7 каждому типовому запросу сопоставлен агент
(check, git-ops, researcher). Канон срабатывает не всегда — нужна
механика: четвёртый и далее counted-вызов за ход отклоняется с подсказкой
маршрута, работа уезжает субагенту.

Кого считаем. Только сессию с маркером запуска HW_ROLE=coordinator (его ставит
лаунчер bin/hw-coordinator) и без agent_id во входе хука — субагенты не
бюджетируются, другая главная сессия без маркера тоже.
Считаются Read, Bash, Grep, Edit, WebFetch. Agent, SendMessage,
AskUserQuestion не считаются; правка файла плана (путь с .claude/plans)
не считается.

Ход. Счётчик за ход живёт между UserPromptSubmit: это событие сбрасывает
счётчик сессии в файле состояния, PreToolUse — наращивает. Состояние —
$HW_BUDGET_STATE_DIR или ~/.local/state/hollywool-agents/budget/<session>.json,
read-modify-write под flock. Любой сбой счётчика — не блокировать (это гейт
экономии, а не безопасности): хук молчит и разрешает вызов.

Отказ. JSON с permissionDecision deny и подсказкой маршрута; вход не разобрать
или событие чужое — прежнее поведение (пусто, rc 0). Зарегистрировать в
~/.claude/settings.json после слияния — фрагмент в описании PR
(.agent/artifacts/tokens-agents-1010); живые ~/.claude хук не трогает.
"""

import fcntl
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# Считаемые инструменты (план М7: Read/Bash/Grep/Edit/WebFetch; MultiEdit и
# Write не считаются — правка документов и артефактов не маршрут к субагенту).
COUNTED_TOOLS = frozenset({"read", "bash", "grep", "edit", "webfetch"})

# Столько вызовов за ход проходят, четвёртый и далее — отказ (план М7).
BUDGET_LIMIT = 3

# Правка плана не считается: plan-файлы живут в каталоге .claude/plans.
PLAN_MARK = ".claude/plans"

DENY_REASON = (
    "Бюджет координатора: лимит {limit} counted-вызовов ({tool} — {n}-й) за ход. "
    "Отдай работу агенту: check / git-ops / researcher "
    "(инструментом Agent), сам читать и гонять Bash не продолжай."
)


def state_dir() -> Path:
    env = os.environ.get("HW_BUDGET_STATE_DIR")
    if env:
        return Path(env)
    return Path.home() / ".local" / "state" / "hollywool-agents" / "budget"


def agent_id_of(payload: dict) -> str | None:
    """agent_id субагента из входа хука; None — вызов основной сессии.

    Та же обёртка, что в subagent_code_cap: поле приходит верхнеуровнево
    (agent_id/agentId), в tool_input или вложенным объектом с id.
    """
    for key in ("agent_id", "agentId"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    for holder in (payload, payload.get("tool_input")):
        if not isinstance(holder, dict):
            continue
        for key in ("agent", "subagent"):
            value = holder.get(key)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, dict) and isinstance(value.get("id"), str) and value["id"]:
                return value["id"]
    return None


def is_coordinator() -> bool:
    """Роль ставит лаунчер (bin/hw-coordinator), не признак «не субагент»:
    другая главная сессия без маркера не бюджетируется."""
    return os.environ.get("HW_ROLE") == "coordinator"


def counted(tool_name: str, tool_input: dict) -> bool:
    """Read/Bash/Grep/Edit/WebFetch; Edit плана (правка плана) не считается."""
    tool = tool_name.rsplit(".", 1)[-1].lower()
    if tool not in COUNTED_TOOLS:
        return False
    if tool == "edit":
        path = str(tool_input.get("file_path") or "")
        if PLAN_MARK in path.replace("\\", "/"):
            return False
    return True


def reset_counter(session: str) -> None:
    """UserPromptSubmit: новый ход — счётчик сессии в ноль (лучшее усилие)."""
    write_counter(session, 0)


def read_and_bump(session: str) -> int | None:
    """Наращивает счётчик под flock, возвращает новое значение; None — сбой."""
    try:
        path = state_dir()
        path.mkdir(parents=True, exist_ok=True)
        target = path / f"{session}.json"
        with target.with_suffix(".json.lock").open("a", encoding="utf-8") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            try:
                try:
                    state = json.loads(target.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    state = {}
                if not isinstance(state, dict):
                    state = {}
                count = int(state.get("count") or 0) + 1
                state.update({"count": count,
                              "updated": datetime.now(timezone.utc).isoformat()})
                tmp = target.with_suffix(f".json.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
                tmp.replace(target)
                return count
            except (OSError, ValueError, TypeError):
                return None
            finally:
                fcntl.flock(guard, fcntl.LOCK_UN)
    except OSError:
        return None


def write_counter(session: str, value: int) -> bool:
    """Прямая запись счётчика (сброс хода); False — сбой (ход продолжается)."""
    try:
        path = state_dir()
        path.mkdir(parents=True, exist_ok=True)
        target = path / f"{session}.json"
        with target.with_suffix(".json.lock").open("a", encoding="utf-8") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            try:
                tmp = target.with_suffix(f".json.{os.getpid()}.tmp")
                tmp.write_text(json.dumps({"count": value}, ensure_ascii=False),
                               encoding="utf-8")
                tmp.replace(target)
                return True
            finally:
                fcntl.flock(guard, fcntl.LOCK_UN)
    except OSError:
        return False


def deny_json(tool: str, count: int) -> str:
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": DENY_REASON.format(
                limit=BUDGET_LIMIT, tool=tool, n=count),
        }
    }, ensure_ascii=False)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0  # мусорный вход не валяет сессию
    if not isinstance(payload, dict):
        return 0
    event = str(payload.get("hook_event_name") or "")
    session = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
    if event == "UserPromptSubmit":
        if session:
            reset_counter(session)
        return 0
    if event != "PreToolUse":
        return 0
    if not is_coordinator():
        return 0
    if agent_id_of(payload) is not None:
        return 0  # субагент бюджетом не ограничен
    if not session:
        return 0  # негде держать счётчик — не блокировать
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
    tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    if not counted(tool_name, tool_input):
        return 0
    count = read_and_bump(session)
    if count is None:
        return 0  # сбой счётчика — не блокировать
    if count > BUDGET_LIMIT:
        print(deny_json(tool_name.rsplit(".", 1)[-1], count))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
