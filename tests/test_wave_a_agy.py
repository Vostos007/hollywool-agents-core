import json
import os
import subprocess
import sys
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[1] / "hooks"


def run_hook(tmp_path, hook, command):
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": command}},
               "hookEventName": "PreToolUse", "cwd": str(tmp_path)}
    env = {**os.environ, "HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state"),
           "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, str(HOOKS / hook)], input=json.dumps(payload),
                          text=True, capture_output=True, env=env, cwd=tmp_path)


def test_agy_normal_pass_uses_native_allow(tmp_path):
    for hook in ("no_hidden_agents.py", "noise_rewrite.py"):
        result = run_hook(tmp_path, hook, "echo hello")
        assert result.returncode == 0
        assert json.loads(result.stdout) == {"decision": "allow"}


def test_agy_malformed_tool_calls_fail_closed(tmp_path):
    env = {**os.environ, "HW_HOOK_FORMAT": "antigravity"}
    for raw in ('{', json.dumps({"toolCall": {}}),
                json.dumps({"toolCall": {"name": "run_command", "args": []}})):
        result = subprocess.run([sys.executable, str(HOOKS / "no_hidden_agents.py")],
                                input=raw, text=True, capture_output=True, env=env, cwd=tmp_path)
        assert result.returncode == 0
        assert json.loads(result.stdout)["decision"] == "deny"


def test_agy_strict_args_and_advisory_malformed_input(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "HW_HOOK_FORMAT": "antigravity"}
    for payload in ({"toolCall": {"name": "run_command", "args": {"cmd": "echo ok"}}},
                    {"toolCall": {"name": "apply_patch", "args": []}}):
        result = subprocess.run([sys.executable, str(HOOKS / "no_hidden_agents.py")],
                                input=json.dumps(payload), text=True, capture_output=True, env=env)
        assert json.loads(result.stdout)["decision"] == "deny"
    for hook in ("noise_rewrite.py", "gh_watch_hint.py"):
        for raw in ("{", '{"toolCall": {}}'):
            result = subprocess.run([sys.executable, str(HOOKS / hook)], input=raw,
                                    text=True, capture_output=True, env=env, cwd=tmp_path)
            assert result.returncode == 0
            assert json.loads(result.stdout) == {"decision": "allow"}


def test_empty_apply_patch_is_denied(tmp_path):
    env = {**os.environ, 'HOME': str(tmp_path)}
    for payload in ({'tool_name': 'apply_patch'}, {'tool_name': 'apply_patch', 'tool_input': {}},
                    {'toolCall': {'name': 'apply_patch', 'args': {}}}):
        result = subprocess.run([sys.executable, str(HOOKS / 'no_hidden_agents.py')],
                                input=json.dumps(payload), text=True, capture_output=True, env=env)
        assert result.returncode == 2 or json.loads(result.stdout)['decision'] == 'deny'


def test_agy_policy_write_is_denied_as_json(tmp_path):
    result = run_hook(tmp_path, "no_hidden_agents.py", "rm .agent/artifacts/GUARD_POLICY.json")
    assert result.returncode == 0
    assert json.loads(result.stdout)["decision"] == "deny"


def test_agy_stray_agent_launch_is_denied_and_canonical_commands_pass(tmp_path):
    for bad in (
        "orca orchestration worker-start --task task_1 --terminal term_1",
        "orca agent launch --agent codex",
        "orca chat create --provider claude",
        "codex exec hello",
    ):
        result = run_hook(tmp_path, "no_hidden_agents.py", bad)
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data["decision"] == "deny", bad
        assert "hw-run" in data["reason"], bad
    for ok in (
        "orca orchestration reply --id msg_1 --body done",
        "orca chat rename --name 'Fix CI'",
        "hw-run status job-20261221T180000-abcdef",
        "horcachat codex 'focus'",
    ):
        result = run_hook(tmp_path, "no_hidden_agents.py", ok)
        assert result.returncode == 0
        assert json.loads(result.stdout) == {"decision": "allow"}, ok


def test_agy_missing_command_is_denied_as_json(tmp_path):
    result = run_hook(tmp_path, "no_hidden_agents.py", None)
    assert result.returncode == 0
    assert json.loads(result.stdout)["decision"] == "deny"


def test_agy_noise_rewrite_uses_native_overwrite(tmp_path):
    result = run_hook(tmp_path, "noise_rewrite.py", "tail example.log")
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"decision": "allow", "overwrite": {"CommandLine": "tail -n 100 example.log"}}


def test_agy_watch_hint_is_nonblocking_and_json(tmp_path):
    result = run_hook(tmp_path, "gh_watch_hint.py", "gh run watch 42")
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["decision"] == "allow"
    assert "hw-ci wait" in data["reason"]
