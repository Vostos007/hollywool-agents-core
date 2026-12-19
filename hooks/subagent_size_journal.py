#!/usr/bin/env python3
"""PostToolUse(Agent): журнал замера длинных ответов субагентов (М8).

Зачем. Решение о переводе агентов на дешёвые модели (решение владельца 10.10)
нуждается в замере: кто из субагентов возвращает больше лимита. Хук ничего не
блокирует и ничего не пишет в контекст — только дописывает строку в журнал
замера расхода: {ts, agent, agent_id, bytes, lines, session}.

Лимит из плана: ~2 КБ или больше 10 строк. session — маркер сессии
координатора HW_SESSION_ID из лаунчера bin/hw-coordinator, без него —
session_id из payload хука.

Отказ записи (нет каталога, нет прав) — ход не ломается: хук молчит и всегда
отвечает rc 0 без stdout. Зарегистрировать в ~/.claude/settings.json после
слияния — фрагмент в описании PR; живые ~/.claude хук не трогает.
"""

import fcntl
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

LIMIT_BYTES = 2048   # ~2 КБ (план М8)
LIMIT_LINES = 10


def journal_path() -> Path:
    env = os.environ.get("HW_STATE_DIR")
    base = Path(env) if env else Path.home() / ".local" / "state" / "hollywool-agents"
    return base / "measure" / "subagent_sizes.jsonl"


def agent_id_of(payload: dict) -> str | None:
    """agent_id субагента; те же обёртки, что в subagent_code_cap."""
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


def response_text(tool_response) -> str:
    """Текст ответа субагента: строка — как есть; dict с полем content —
    этот текст (форма tool_result агента); иначе JSON-вид — тогда честно
    считается только размер, экранированные переводы строк линий не дают."""
    if isinstance(tool_response, str):
        return tool_response
    if isinstance(tool_response, dict) and isinstance(tool_response.get("content"), str):
        return tool_response["content"]
    try:
        return json.dumps(tool_response, ensure_ascii=False)
    except (TypeError, ValueError):
        return ""


def session_marker(payload: dict) -> str:
    """Маркер сессии строки журнала: лаунчер координатора, иначе payload."""
    env = os.environ.get("HW_SESSION_ID")
    if env:
        return env
    session = payload.get("session_id")
    return session if isinstance(session, str) else ""


def record_row(agent: str | None, agent_id: str | None, text: str, session: str) -> bool:
    """Одна строка в журнал; False — записать не удалось (ход не ломается)."""
    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "agent": agent or "",
        "agent_id": agent_id or "",
        "bytes": len(text.encode("utf-8", errors="replace")),
        "lines": len(text.splitlines()),
        "session": session,
    }
    try:
        path = journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = path.with_suffix(".jsonl.lock")
        with lock.open("a", encoding="utf-8") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            try:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            finally:
                fcntl.flock(guard, fcntl.LOCK_UN)
        return True
    except OSError:
        return False


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0  # мусорный вход не валяет сессию
    if not isinstance(payload, dict):
        return 0
    if str(payload.get("hook_event_name") or "") != "PostToolUse":
        return 0
    tool = str(payload.get("tool_name") or payload.get("toolName") or "")
    if tool.rsplit(".", 1)[-1].lower() not in {"agent", "task"}:
        return 0
    text = response_text(payload.get("tool_response"))
    if not text:
        return 0
    agent_input = payload.get("tool_input") or {}
    agent = agent_input.get("subagent_type") if isinstance(agent_input, dict) else None
    if not isinstance(agent, str):
        agent = None
    if len(text.encode("utf-8", errors="replace")) <= LIMIT_BYTES and \
            len(text.splitlines()) <= LIMIT_LINES:
        return 0  # ответ в лимите — журнал не растёт
    record_row(agent, agent_id_of(payload), text, session_marker(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
