#!/usr/bin/env python3
"""PostToolUse/PreToolUse(Edit|Write|MultiEdit|NotebookEdit): потолок кода субагента.

Правило «субагенту код до 10 строк» жило только текстом и ничего не проверяло:
координатор трижды отдавал код субагентам (hollywool-agents #165, #169), хотя
код пишет отдельный исполнитель (hw-run). Хук считает ФАКТИЧЕСКИЕ изменённые строки кода субагента,
а не слова в наряде — защита по подстроке не отличает данные от команды.

Как работает:
  - PostToolUse правки: субагент определён по `agent_id` во входе хука;
    изменённые строки (`.md`, `.agent/artifacts`, `docs/backlog` не считаются)
    суммируются по agent_id в state-файле;
  - следующий PreToolUse правки этого субагента при сумме больше 10 получает
    предупреждение (JSON additionalContext при rc 0, правка проходит):
    «код больше 10 строк — отдельному исполнителю (hw-run); это предупреждение»;
  - маркер владельца `ALLOW_SUBAGENT_CODE=1` в overrides.log (строка с
    agent_id) снимает предупреждение для этого agent_id — как ALLOW_HEADLESS_AGENT=1,
    обхода флагом у исполнителя нет;
  - нет agent_id во входе — хук молчит, пишет в stderr «нет agent_id» и не
    блокирует основную сессию.

Зарегистрировать в ~/.claude/settings.json должен координатор после слияния
(фрагмент - в описании PR), живые ~/.claude хук не трогает.
"""

import json
import os
import re
import sys
from pathlib import Path

# Потолок строк кода за субагента (решение владельца, наряд canon-no-bypass).
SUBAGENT_CODE_CAP = 10

EDIT_TOOLS = frozenset({"edit", "write", "multiedit", "notebookedit"})

# Не код: документы и журналы потолком не ограничиваются.
EXCLUDED_MARKS = (".agent/artifacts", "docs/backlog")


def root() -> Path:
    return Path(__file__).resolve().parents[1]


def state_path() -> Path:
    env = os.environ.get("SUBAGENT_CAP_STATE")
    return Path(env) if env else root() / "orchestration/state/subagent_code_cap.json"


def overrides_log() -> Path:
    env = os.environ.get("OVERRIDES_LOG")
    return Path(env) if env else root() / "orchestration/state/overrides.log"


def agent_id_of(payload: dict) -> str | None:
    """agent_id субагента из входа хука; None — вызов основной сессии.

    Поле могло прийти в разных обёртках: верхнеуровнево (`agent_id`/`agentId`),
    в `tool_input`, или вложенным объектом с `id` (`agent: {"id": ...}`).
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


def excluded(path: str) -> bool:
    if path.endswith((".md", ".mdx", ".rst", ".txt")):
        return True
    normalized = path.replace("\\", "/").lower()
    return any(mark in normalized for mark in EXCLUDED_MARKS)


def changed_lines(tool_name: str, tool_input: dict) -> int:
    """Фактически изменённые строки вызова правки (не считая исключённых путей)."""
    path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
    if excluded(path):
        return 0
    tool = tool_name.rsplit(".", 1)[-1].lower()
    if tool == "write":
        content = tool_input.get("content")
        return len(content.splitlines()) if isinstance(content, str) else 0
    if tool == "notebookedit":
        source = tool_input.get("new_source")
        return len(source.splitlines()) if isinstance(source, str) else 0
    # Edit/MultiEdit: считаем строки новых текстов правок.
    edits = tool_input.get("edits") if tool == "multiedit" else [tool_input]
    total = 0
    for edit in edits if isinstance(edits, list) else []:
        if not isinstance(edit, dict):
            continue
        new = edit.get("new_string")
        total += len(new.splitlines()) if isinstance(new, str) else 0
    return total


def allowed_by_owner(agent_id: str) -> bool:
    """Маркер владельца: строка с ALLOW_SUBAGENT_CODE=1 и РОВНО этим agent_id.

    Сравнение точное по токену `agent_id=<id>`: подстрока ловила бы sub-1 в
    чужой записи `agent_id=sub-10` и снимала запрет не тому субагенту.
    """
    marker = re.compile(r"agent_id=(\S+)")
    try:
        for line in overrides_log().read_text(encoding="utf-8").splitlines():
            if "ALLOW_SUBAGENT_CODE=1" not in line:
                continue
            for found in marker.finditer(line):
                if found.group(1) == agent_id:
                    return True
    except OSError:
        pass
    return False


def read_total(agent_id: str) -> int:
    try:
        state = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    return int(state.get(agent_id) or 0) if isinstance(state, dict) else 0


def add_lines(agent_id: str, lines: int) -> None:
    """Атомарное накопление: flock на отдельном lock-файле держит весь
    read-modify-write. Без блокировки 11 параллельных PostToolUse по одной
    строке теряли инкременты (счётчик 8 из 11) — субагент уходил за потолок.
    """
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    import fcntl

    with path.with_suffix(".json.lock").open("a", encoding="utf-8") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        try:
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                state = {}
            if not isinstance(state, dict):
                state = {}
            state[agent_id] = int(state.get(agent_id) or 0) + lines
            tmp = path.with_suffix(f".json.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)
        finally:
            fcntl.flock(guard, fcntl.LOCK_UN)


WARN_TEXT = (
    f"ПРЕДУПРЕЖДЕНИЕ: субагент набрал больше {SUBAGENT_CODE_CAP} строк кода. "
    "Код пишет отдельный исполнитель (hw-run), субагенту — правка до 10 строк. "
    "Правка пропущена — это предупреждение, а не запрет. Снятие — по решению "
    "владельца: строка `ALLOW_SUBAGENT_CODE=1 agent_id=<id>` в overrides.log."
)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0  # хук 1c: мусорный вход не валяет сессию
    if not isinstance(payload, dict):
        return 0
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
    event = str(payload.get("hook_event_name") or payload.get("event") or "")
    if tool_name.rsplit(".", 1)[-1].lower() not in EDIT_TOOLS:
        return 0
    if event and not event.replace("_", "").lower().endswith("tooluse"):
        return 0  # чужое событие — не наша забота
    agent_id = agent_id_of(payload)
    if agent_id is None:
        # Основная сессия (нет agent_id) не блокируется никогда.
        sys.stderr.write("subagent_code_cap: нет agent_id\n")
        return 0
    if event.lower().startswith("post") or event == "after_tool_call":
        add_lines(agent_id, changed_lines(tool_name, payload.get("tool_input") or {}))
        return 0
    # PreToolUse (и события без явного имени — предохранитель считает их проверкой).
    if allowed_by_owner(agent_id):
        return 0
    if read_total(agent_id) > SUBAGENT_CODE_CAP:
        # Решение владельца 27.09: счёт строк остаётся, правка проходит —
        # предупреждение в контекст субагента, без блока (additionalContext, rc 0).
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": WARN_TEXT,
            }
        }, ensure_ascii=False))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
