"""Сторож-подсказка PreToolUse(Bash): цикл или watch с gh (наряд load-plan, п.4).

Три положительных и три отрицательных примера из брифа: подсказка печатается
только на настоящий цикл/ждущий вызов gh и не срабатывает ни на одиночный gh,
ни на текст в кавычках данных. Только подсказка, не блокировка.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks" / "gh_watch_hint.py"

POSITIVE = [
    "while true; do gh pr checks 12; sleep 30; done",
    "gh run watch 1234567890",
    "gh pr checks 12 --watch",
    "bash -c 'while true; do gh run watch 1; sleep 30; done'",
    'sh -c "gh run watch 1"',
    "while true\ndo\ngh pr checks 1\nsleep 30\ndone",
    "bash -c 'while true\ndo\ngh pr checks 1\nsleep 30\ndone'",
]
NEGATIVE = [
    "printf '%s\\n' ';' 'while' ';' 'sleep' ';' 'gh'",
    "gh pr view 12",
    "echo 'while true; do gh run watch 1; sleep 30; done'",
    "for f in *.log; do grep -l gh \"$f\"; done",
    "echo 'example bash -c gh run watch 123'",
    "printf '%s' 'example bash -c gh run watch 123'",
    "grep 'example bash -c gh run watch 123' file",
    "echo ok # bash -c gh run watch 123",
    "cat <<'EOF'\nbash -c gh run watch 123\nEOF",
    "gh pr checks 12 --jq '\" --watch \"'",
    "echo \"gh run watch 1\"",
    "gh pr comment 12 --body 'gh run watch 1'",
    "while false; do echo ok; done; sleep 1; gh pr view 12",
    "gh pr checks 12 --jq '--watch'",
]


def run_hook(command):
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    return subprocess.run([sys.executable, str(HOOK)], input=payload,
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("command", POSITIVE)
def test_loop_or_watch_with_gh_gets_hint(command):
    result = run_hook(command)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    hint = data["hookSpecificOutput"]["additionalContext"]
    assert "hw-ci wait" in hint
    assert data["hookSpecificOutput"].get("permissionDecision") != "deny"


@pytest.mark.parametrize("command", NEGATIVE)
def test_plain_gh_or_quoted_data_stay_silent(command):
    result = run_hook(command)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("raw", [b"[" * 10000 + b"0" + b"]" * 10000, b"", b"\xff\xfe", b"[]"])
def test_arbitrary_input_never_blocks(raw):
    result = subprocess.run([sys.executable, str(HOOK)], input=raw,
                            capture_output=True, timeout=30)
    assert result.returncode == 0
    assert result.stdout == b""
    assert result.stderr == b""


def test_agy_hint_is_visible_in_json(tmp_path):
    payload = {'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'gh run watch 1'}}}
    result = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                            capture_output=True, text=True, timeout=30)
    data = json.loads(result.stdout)
    assert result.returncode == 0 and data['decision'] == 'allow'
    assert 'hw-ci wait' in data['reason']


def test_broken_input_and_foreign_events_are_silent():
    for stdin in ("", "это не json {{{", '{"hook_event_name": "InstructionsLoaded"}',
                  json.dumps({"tool_name": "Bash", "tool_input": {"command": "echo '"}})):
        result = subprocess.run([sys.executable, str(HOOK)], input=stdin,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0
        assert result.stdout == ""
        assert "Traceback" not in result.stderr
