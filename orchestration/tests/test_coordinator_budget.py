"""Бюджет инструментов координатора (наряд tokens-agents-1010, М7) и лаунчер.

Пары прогонов плана: 4-й Bash в ходе координатора отклонён (JSON отказа цел
и разбирается json.loads); 20 Bash у субагента и у проверяющего полосы
(нет HW_ROLE) проходят. Agent/SendMessage/AskUserQuestion и правка плана
не считаются; UserPromptSubmit сбрасывает ход; сбой счётчика не блокирует.

Лаунчер: bin/hw-coordinator ставит HW_ROLE=coordinator и HW_SESSION_ID;
команды панелей воркера и проверяющего из lane_start.scoped маркера не имеют.
"""
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BUDGET = REPO / "hooks" / "coordinator_budget.py"
LIMIT = 3  # BUDGET_LIMIT хука: столько проходят, 4-й — отказ


def run_hook(payload, env_extra, raw=None):
    env = {k: v for k, v in os.environ.items()
           if k not in {"HW_ROLE", "HW_BUDGET_STATE_DIR"}}
    env.update(env_extra)
    result = subprocess.run(
        [sys.executable, str(BUDGET)], input=raw if raw is not None else json.dumps(payload),
        capture_output=True, text=True, env=env, timeout=30)
    assert "Traceback" not in result.stderr, result.stderr[-300:]
    return result


def turn(session="s1"):
    return {"hook_event_name": "PreToolUse", "session_id": session,
            "tool_name": "Bash", "tool_input": {"command": "ls"}}


def test_fourth_bash_in_turn_denied(tmp_path):
    """(+) 4-й Bash в ходе координатора отклонён, JSON отказа цел."""
    env = {"HW_ROLE": "coordinator", "HW_BUDGET_STATE_DIR": str(tmp_path / "st")}
    outputs = []
    for _ in range(4):
        r = run_hook(turn(), env)
        outputs.append(r.stdout)
    assert outputs[0] == "" and outputs[1] == "" and outputs[2] == ""
    decision = json.loads(outputs[3])  # целый JSON, разбирается json.loads
    spec = decision["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    assert spec["permissionDecision"] == "deny"
    assert "check / git-ops / researcher" in spec["permissionDecisionReason"]


def test_twenty_bash_in_subagent_pass(tmp_path):
    """(−) субагент (есть agent_id): 20 Bash проходят без отказа."""
    env = {"HW_ROLE": "coordinator", "HW_BUDGET_STATE_DIR": str(tmp_path / "st")}
    payload = dict(turn(), agent_id="agent-1")
    for _ in range(20):
        assert run_hook(payload, env).stdout == ""


def test_twenty_bash_without_role_marker_pass(tmp_path):
    """(−) проверяющий полосы — главная сессия без HW_ROLE: 20 Bash проходят."""
    env = {"HW_BUDGET_STATE_DIR": str(tmp_path / "st")}
    for _ in range(20):
        assert run_hook(turn(), env).stdout == ""


def test_uncounted_tools_do_not_burn_budget(tmp_path):
    """(−) Agent, SendMessage, AskUserQuestion и правка плана не считаются:
    20 вызовов — бюджет не тронут, 3 счётаемых после них проходят."""
    env = {"HW_ROLE": "coordinator", "HW_BUDGET_STATE_DIR": str(tmp_path / "st")}
    for tool in ("Agent", "SendMessage", "AskUserQuestion"):
        for _ in range(20):
            payload = {"hook_event_name": "PreToolUse", "session_id": "s1",
                       "tool_name": tool, "tool_input": {}}
            assert run_hook(payload, env).stdout == ""
    plan = {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Edit",
            "tool_input": {"file_path": "/example/.claude/plans/humaniser.md",
                           "new_string": "x"}}
    for _ in range(20):
        assert run_hook(plan, env).stdout == ""
    for _ in range(LIMIT):
        assert run_hook(turn(), env).stdout == ""


def test_user_prompt_submit_resets_turn(tmp_path):
    """(+) UserPromptSubmit начинает новый ход: после отказа счётчик в ноль."""
    env = {"HW_ROLE": "coordinator", "HW_BUDGET_STATE_DIR": str(tmp_path / "st")}
    for _ in range(LIMIT + 1):
        run_hook(turn(), env)
    reset = {"hook_event_name": "UserPromptSubmit", "session_id": "s1"}
    assert run_hook(reset, env).stdout == ""
    for _ in range(LIMIT):
        assert run_hook(turn(), env).stdout == ""


def test_denied_stays_denied_without_reset(tmp_path):
    """(−) без UserPromptSubmit счётчик не сбрасывается: отказ держится и на «следующем ходе»."""
    env = {"HW_ROLE": "coordinator", "HW_BUDGET_STATE_DIR": str(tmp_path / "st")}
    for _ in range(LIMIT):
        assert run_hook(turn(), env).stdout == ""
    for _ in range(2):
        assert json.loads(run_hook(turn(), env).stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_broken_counter_does_not_block(tmp_path):
    """(−) сбой счётчика (каталог состояния — файл) — ход не блокируется."""
    broken = tmp_path / "st"
    broken.write_text("не каталог", encoding="utf-8")
    env = {"HW_ROLE": "coordinator", "HW_BUDGET_STATE_DIR": str(broken)}
    for _ in range(LIMIT + 5):
        assert run_hook(turn(), env).stdout == ""


def test_broken_input_is_silent(tmp_path):
    """(−) неразобранный вход — rc 0, пусто, без трейсбека."""
    env = {"HW_ROLE": "coordinator", "HW_BUDGET_STATE_DIR": str(tmp_path / "st")}
    r = run_hook({}, env, raw="это не json {{{")
    assert r.returncode == 0 and r.stdout == ""


def test_session_scoped_counters(tmp_path):
    """(+) счётчики разных сессий не смешиваются."""
    env = {"HW_ROLE": "coordinator", "HW_BUDGET_STATE_DIR": str(tmp_path / "st")}
    for _ in range(LIMIT):
        run_hook(turn("sA"), env)
    assert run_hook(turn("sB"), env).stdout == ""
    assert run_hook(turn("sA"), env).stdout != ""


def test_launcher_sets_role_marker(tmp_path):
    """(+) bin/hw-coordinator ставит HW_ROLE=coordinator и HW_SESSION_ID."""
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "claude").write_text(
        '#!/bin/sh\nprintf \'HW_ROLE=%s HW_SESSION_ID=%s\\n\' "$HW_ROLE" "$HW_SESSION_ID"\n',
        encoding="utf-8")
    (fake / "claude").chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ.get('PATH', '')}"}
    r = subprocess.run(["sh", str(REPO / "bin" / "hw-coordinator"), "--model", "sonnet"],
                       capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0
    assert "HW_ROLE=coordinator" in r.stdout
    assert "HW_SESSION_ID=coord-" in r.stdout
