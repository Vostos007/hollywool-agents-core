"""Наряд canon-no-bypass: потолок кода субагента (hooks/subagent_code_cap.py).

Сценарий решающей проверки: субагент, правящий 11 строк кода, получает
предупреждение (rc 0 + JSON additionalContext, правка проходит); основная
сессия (нет agent_id) и документы не затрагиваются; маркер владельца
ALLOW_SUBAGENT_CODE=1 в overrides.log снимает предупреждение.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
HOOK = REPO / "hooks" / "subagent_code_cap.py"
CAP = 10


def run_hook(payload: dict, tmp: Path, *, state: dict | None = None,
             overrides: str = "") -> subprocess.CompletedProcess:
    state_file = tmp / "state" / "subagent_code_cap.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state or {}), encoding="utf-8")
    log = tmp / "state" / "overrides.log"
    log.write_text(overrides, encoding="utf-8")
    env = {**os.environ,
           "SUBAGENT_CAP_STATE": str(state_file),
           "OVERRIDES_LOG": str(log)}
    return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                          capture_output=True, text=True, env=env, timeout=30)


def edit_payload(event: str, lines: int, agent: str | None = "sub-1") -> dict:
    payload = {
        "hook_event_name": event,
        "tool_name": "Edit",
        "tool_input": {
            "file_path": "/repo/src/mod.py",
            "old_string": "x = 1\n",
            "new_string": "".join(f"line{i} = {i}\n" for i in range(lines)),
        },
    }
    if agent is not None:
        payload["agent_id"] = agent
    return payload


def warn_note(result: subprocess.CompletedProcess) -> dict:
    """additionalContext предупреждения из stdout хука (решение 27.09: rc 0 + JSON)."""
    note = json.loads(result.stdout)["hookSpecificOutput"]
    assert note["hookEventName"] == "PreToolUse"
    return note


def test_subagent_11_lines_warns(tmp_path):
    state = {"sub-1": CAP + 1}  # после PostToolUse: уже 11 строк за субагентом
    r = run_hook(edit_payload("PreToolUse", 5), tmp_path, state=state)
    assert r.returncode == 0
    context = warn_note(r)["additionalContext"]
    assert "больше 10 строк" in context
    assert "hw-run" in context


def test_subagent_10_lines_passes(tmp_path):
    r = run_hook(edit_payload("PreToolUse", 5), tmp_path, state={"sub-1": CAP - 5})
    assert r.returncode == 0
    assert r.stdout == ""


def test_post_accumulates(tmp_path):
    r = run_hook(edit_payload("PostToolUse", 11), tmp_path)
    assert r.returncode == 0
    state_file = tmp_path / "state" / "subagent_code_cap.json"
    assert json.loads(state_file.read_text())["sub-1"] == 11


def test_main_session_not_blocked(tmp_path):
    """Нет agent_id — хук молчит, не блокирует основную сессию, но пишет в stderr."""
    r = run_hook(edit_payload("PreToolUse", 500, agent=None), tmp_path)
    assert r.returncode == 0
    assert "нет agent_id" in r.stderr
    assert r.stdout == ""


def test_markdown_not_counted(tmp_path):
    payload = edit_payload("PostToolUse", 50)
    payload["tool_input"]["file_path"] = "/repo/docs/note.md"
    run_hook(payload, tmp_path)
    state = json.loads((tmp_path / "state" / "subagent_code_cap.json").read_text())
    assert state["sub-1"] == 0


def test_owner_marker_exact_agent(tmp_path):
    """Возврат attempt 1: sub-10 в журнале не снимает предупреждение с sub-1 (подстрока лгалa)."""
    overrides = "2026-09-25T10:00:00+00:00 ALLOW_SUBAGENT_CODE=1 agent_id=sub-10 владелец\n"
    r = run_hook(edit_payload("PreToolUse", 5, agent="sub-1"), tmp_path,
                 state={"sub-1": 999}, overrides=overrides)
    assert r.returncode == 0
    assert "hw-run" in warn_note(r)["additionalContext"]
    r2 = run_hook(edit_payload("PreToolUse", 5, agent="sub-10"), tmp_path,
                  state={"sub-10": 999}, overrides=overrides)
    assert r2.returncode == 0
    assert r2.stdout == ""


def test_owner_marker_lifts_warning(tmp_path):
    overrides = "2026-09-25T10:00:00+00:00 ALLOW_SUBAGENT_CODE=1 agent_id=sub-1 владелец\n"
    r = run_hook(edit_payload("PreToolUse", 5), tmp_path,
                 state={"sub-1": 999}, overrides=overrides)
    assert r.returncode == 0
    assert r.stdout == ""


def test_owner_marker_other_agent_still_warned(tmp_path):
    overrides = "2026-09-25T10:00:00+00:00 ALLOW_SUBAGENT_CODE=1 agent_id=sub-2\n"
    r = run_hook(edit_payload("PreToolUse", 5), tmp_path,
                 state={"sub-1": 999}, overrides=overrides)
    assert r.returncode == 0
    assert "hw-run" in warn_note(r)["additionalContext"]


def test_non_edit_tool_ignored(tmp_path):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": "ls"}, "agent_id": "sub-1"}
    r = run_hook(payload, tmp_path, state={"sub-1": 999})
    assert r.returncode == 0


def test_malformed_input_no_crash(tmp_path):
    env = {**os.environ, "SUBAGENT_CAP_STATE": str(tmp_path / "s.json")}
    r = subprocess.run([sys.executable, str(HOOK)], input="не json",
                       capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0 and "Traceback" not in r.stderr


@pytest.mark.parametrize("cap_renamed", [False])
def test_threshold_is_module_constant(cap_renamed):
    """Порог читается из константы модуля — отрицательный прогон (объектив 6)
    правит ровно одно место."""
    import ast
    tree = ast.parse(HOOK.read_text(encoding="utf-8"))
    consts = [n.value for n in ast.walk(tree)
              if isinstance(n, ast.Assign)
              and any(getattr(t, "id", "") == "SUBAGENT_CODE_CAP" for t in n.targets)
              and isinstance(n.value, ast.Constant)]
    assert [c.value for c in consts] == [CAP]


def test_parallel_post_tool_use_no_lost_updates(tmp_path):
    """Возврат attempt 3: 20 одновременных PostToolUse по 1 строке — без
    потерянных обновлений; следующий PreToolUse обязан предупредить (rc=0 + JSON)."""
    import concurrent.futures

    state_file = tmp_path / "state" / "subagent_code_cap.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text("{}", encoding="utf-8")
    (tmp_path / "state" / "overrides.log").write_text("", encoding="utf-8")
    env = {**os.environ,
           "SUBAGENT_CAP_STATE": str(state_file),
           "OVERRIDES_LOG": str(tmp_path / "state" / "overrides.log")}

    def one(_: int) -> int:
        r = subprocess.run([sys.executable, str(HOOK)],
                           input=json.dumps(edit_payload("PostToolUse", 1)),
                           capture_output=True, text=True, env=env, timeout=30)
        return r.returncode

    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
        rcs = list(pool.map(one, range(20)))
    assert all(rc == 0 for rc in rcs), rcs
    total = json.loads(state_file.read_text())["sub-1"]
    assert total == 20, f"потеряно {20 - total} обновлений"
    r = run_hook(edit_payload("PreToolUse", 1), tmp_path,
                 state=json.loads(state_file.read_text()))
    assert r.returncode == 0
    assert "hw-run" in warn_note(r)["additionalContext"]
