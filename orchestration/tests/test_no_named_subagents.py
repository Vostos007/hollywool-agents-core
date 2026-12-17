"""Хук no_named_subagents: Agent с непустым name отказан, остальное пропущено."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "hooks" / "no_named_subagents.py"


def run(stdin: str):
    r = subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True,
                       text=True, timeout=30)
    return r.returncode, r.stdout, r.stderr


def agent(**tool_input):
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Agent",
                       "tool_input": tool_input})


def test_named_agent_denied():
    rc, out, _ = run(agent(name="probe-x", prompt="сделай"))
    assert rc == 0
    spec = json.loads(out)["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    assert spec["permissionDecision"] == "deny"
    assert "SendMessage по agentId" in spec["permissionDecisionReason"]
    assert "решение владельца 28.10" in spec["permissionDecisionReason"]


@pytest.mark.parametrize("tool_input", [
    {"prompt": "сделай"},
    {"name": "", "prompt": "x"},
    {"name": "   ", "prompt": "x"},
    {"name": None, "prompt": "x"},
])
def test_unnamed_agent_passes(tool_input):
    assert run(agent(**tool_input)) == (0, "", "")


def test_other_tool_passes_even_with_name():
    payload = json.dumps({"tool_name": "SendMessage", "tool_input": {"name": "x"}})
    assert run(payload) == (0, "", "")


def test_name_only_in_text_is_not_matched():
    # подстрока в prompt не считается: разбирается только поле name
    assert run(agent(prompt='"name": "probe-x"')) == (0, "", "")


@pytest.mark.parametrize("stdin", ["", "{не json", "[]", "null",
                                   '{"tool_name": "Agent", "tool_input": "x"}'])
def test_broken_input_skipped(stdin):
    assert run(stdin) == (0, "", "")
