#!/usr/bin/env python3
"""PreToolUse(Agent): субагент без `name`.

Решение владельца 28.10: субагент закрывается сразу после своей задачи, новая
задача - новый субагент. При включённых teams Agent с непустым `name` становится
teammate и висит idle до ручной остановки; без `name` он кончается после итога
(продолжить - SendMessage по agentId). Хук отказывает вызову Agent с непустым name.

Только разбор поля tool_input.name, поиска по подстроке в тексте нет.
Битый вход, другой инструмент, пустой или отсутствующий name - пропуск (exit 0, пусто).
"""

import json
import sys

REASON = (
    "Субагент без name: он закроется сам после итога. "
    "Продолжить — SendMessage по agentId (решение владельца 28.10)"
)


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
    except Exception:
        return 0
    if not isinstance(payload, dict) or payload.get("tool_name") != "Agent":
        return 0
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    name = tool_input.get("name")
    if not isinstance(name, str) or not name.strip():
        return 0
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": REASON,
        }
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
