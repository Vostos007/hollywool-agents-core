#!/usr/bin/env python3
"""PreToolUse-гейт раздачи по заявке (инцидент 10.12: «подбор набора по цвету»).

Оркестратор в hollywool-agents начал разбор запроса про Shopware-наборы, хотя наборы
уже вели живые сессии в другом репо с заявкой hw-board. Гейт закрывает именно этот
провал: раздача (Agent/Task), в чьём промпте упомянута сущность с ЖИВОЙ заявкой
hw-board ДРУГОГО владельца, отклоняется с текстом «передай ему (hw-peers send
--kind handoff) или получи передачу (hw-board handoff), сам не начинай». Своя
заявка на ту же сущность — пропуск. Заявок нет — молчим: эвристик по веткам в
блокировке нет.

Раунд 3 PR #796 (решения A–B): раздачу через Bash-команду `hw-run task` проверяет
сам hw-run — после чтения промпта/брифа (--prompt-file из своей рабочей папки, тот
же read_prompt_file) и до резерва слота. Bash-ветку из гейта убрали целиком: хук не
обязан парсить оболочку (кавычки вокруг флага, `cd` в другой каталог, текст после
`;` в комментарии — не его класс задач), а текст, который достанется заданию, всё
равно видит только сам hw-run. Гейт проверяет инструменты раздачи оболочек, которые hw-run не читает. Правило совпадения сущности и чтение живых
заявок — общие (tools/hw-peers/hw_peers.py), чтобы гейт и hw-run не разъехались.

Держатель заявки — текущий entries.owner записи (после `hw-board handoff` заявка
следует за владельцем, а не за id записи).

Формы вывода — как у соседних хуков (subagent_model_gate, tool_payload):
Claude/Codex — JSON hookSpecificOutput.permissionDecision=deny (код 0);
AGY — `{"decision": "deny", "reason": …}` / `{"decision": "allow"}`.

Падение/таймаут/битый вход (в том числе длиннее 65536 байт) — пропуск (fail-open),
но не молчаливый: одна строка в stderr. В hw-run воркере/песочнице — no-op:
заявку уже проверил раздавший оркестратор (а раздачу через hw-run — сам hw-run),
воркер наследует работу легально. Подключение — install/wire_claim_gate.py,
живые настройки руками не правятся.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "hw-peers"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import hw_peers  # noqa: E402
except Exception:  # сломанная установка (нет tools/hw-peers рядом с хуком): fail-open
    hw_peers = None  # noqa: E402
from tool_payload import is_agy_payload  # noqa: E402

DISPATCH_TOOLS = {
    # SendMessage досылает работу уже запущенному субагенту, Workflow запускает сценарий
    "claude": frozenset({"agent", "task", "sendmessage", "workflow"}),
    "codex": frozenset({"spawn_agent", "send_input", "followup_task", "send_message"}),
    # имена из журналов agy 1.5.28 (invoke_subagent) и ревью #796 (swarm, run_workflow,
    # send_message — досылка субагенту, define_subagent — его системный промпт);
    # manage_subagents и manage_task только смотрят и останавливают — не раздача
    "agy": frozenset({"agent", "task", "invoke_subagent", "swarm", "run_workflow",
                      "send_message", "define_subagent"}),
}
DISPATCH_TOOL_NAMES = frozenset().union(*DISPATCH_TOOLS.values())


def _deny_json(reason: str) -> str:
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        },
        ensure_ascii=False,
    )


def _is_worker_or_sandbox(env: dict[str, str]) -> bool:
    return bool(env.get("HW_RUN_JOB_ID") or env.get("HW_RUN_CONFINEMENT"))


def _flatten(value, budget: int = 131072) -> str:
    """Все строки tool_input (значения, списки, вложенные словари) в один текст."""
    parts: list[str] = []

    def walk(node) -> None:
        if isinstance(node, str):
            parts.append(node)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for item in node.values():
                walk(item)

    walk(value)
    return "\n".join(parts)[:budget]


def _dispatch_text(payload: dict) -> str | None:
    """Текст раздачи — строковые значения tool_input. Bash-команды (включая
    `hw-run task`) гейт не проверяет — их проверяет сам hw-run (решение B)."""
    if is_agy_payload(payload):
        call = payload.get("toolCall")
        if not isinstance(call, dict) or not isinstance(call.get("args"), dict):
            return None
        name = str(call.get("name") or "").rsplit(".", 1)[-1].lower()
        if name in DISPATCH_TOOL_NAMES:
            return _flatten(call["args"])
        return None

    tool = str(payload.get("tool_name") or payload.get("toolName") or "")
    name = tool.rsplit(".", 1)[-1].lower()
    tool_input = payload.get("tool_input") or payload.get("toolInput") or payload.get("input") or {}
    if name in DISPATCH_TOOL_NAMES:
        return _flatten(tool_input if isinstance(tool_input, dict) else payload)
    return None


def main() -> int:
    env = dict(os.environ)
    if _is_worker_or_sandbox(env):
        if is_agy_payload(None) or env.get("HW_HOOK_FORMAT") == "antigravity":
            print(json.dumps({"decision": "allow"}))
        return 0
    try:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536 or len(raw.encode("utf-8")) > 65536:
            # ревью PR #796, раунд 3 (п.7): пропуск не молчаливый
            print("claim_dispatch_gate: вход длиннее 65536 байт — пропуск", file=sys.stderr)
            return _allow(None, env)
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            print("claim_dispatch_gate: вход не JSON-объект — пропуск", file=sys.stderr)
            return _allow(None, env)
    except Exception as exc:
        print(f"claim_dispatch_gate: пропуск после сбоя разбора входа ({type(exc).__name__})", file=sys.stderr)
        return _allow(None, env)

    agy = is_agy_payload(payload) or env.get("HW_HOOK_FORMAT") == "antigravity"
    event = str(payload.get("hook_event_name") or "")
    # Codex/pi формы могут не нести hook_event_name (как в no_hidden_agents):
    # гейтим любой tool-вызов, кроме явно чужого события.
    if not agy and event and event != "PreToolUse":
        return _allow(payload, env)

    try:
        if hw_peers is None:
            raise RuntimeError("hw_peers module unavailable")
        text = _dispatch_text(payload)
        if not text:
            return _allow(payload, env)
        self_key = hw_peers.board_session_key(
            payload, {k: v for k, v in env.items() if isinstance(v, str)}
        )
        claim = hw_peers.foreign_claim_in_text(text, self_key)
        if claim is None:
            return _allow(payload, env)
        reason = hw_peers.claim_conflict_reason(claim["entity"], claim["owner"])
    except Exception as exc:  # fail-open, но не молча
        print(f"claim_dispatch_gate: пропуск после сбоя ({type(exc).__name__}: {str(exc)[:120]})", file=sys.stderr)
        return _allow(payload, env)

    if agy:
        print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
    else:
        print(_deny_json(reason))
    return 0


def _allow(payload, env: dict[str, str]) -> int:
    if is_agy_payload(payload) or (payload is None and env.get("HW_HOOK_FORMAT") == "antigravity"):
        print(json.dumps({"decision": "allow"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
