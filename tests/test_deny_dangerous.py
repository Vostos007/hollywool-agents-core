import json
import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / 'hooks' / 'deny-dangerous.sh'


@pytest.mark.parametrize('shape', ['claude', 'codex', 'agy'])
@pytest.mark.parametrize('command,blocked', [('rm -rf /', True), ('pwd', False),
                                              ('echo ok\nrm -rf /', True), ('printf hello\nrm -rf /', True)])
def test_command_guard(tmp_path, shape, command, blocked):
    patterns = tmp_path / 'patterns'
    patterns.write_text(r'rm -rf /' + '\n')
    payload = {'claude': {'tool_input': {'command': command}},
               'codex': {'tool_input': {'cmd': command}},
               'agy': {'toolCall': {'name': 'run_command', 'args': {'CommandLine': command}}}}[shape]
    env = {**os.environ, 'HOME': str(tmp_path), 'HW_DANGEROUS_PATTERNS_FILE': str(patterns)}
    p = subprocess.run(['bash', str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env)
    if shape == 'agy':
        assert p.returncode == 0
        assert json.loads(p.stdout)['decision'] == ('deny' if blocked else 'allow')
    else:
        assert p.returncode == (2 if blocked else 0)
        assert not p.stdout
        assert bool(p.stderr) == blocked


def test_agy_ignores_conflicting_foreign_fields(tmp_path):
    patterns = tmp_path / 'patterns'
    patterns.write_text('rm -rf /\n')
    env = {**os.environ, 'HOME': str(tmp_path), 'HW_DANGEROUS_PATTERNS_FILE': str(patterns)}
    payload = {'tool_name': 'apply_patch', 'tool_input': {'command': 'pwd'},
               'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'rm -rf /'}}}
    p = subprocess.run(['bash', str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env)
    assert json.loads(p.stdout)['decision'] == 'deny'


def test_patch_text_is_not_a_shell_command(tmp_path):
    patterns = tmp_path / 'patterns'
    patterns.write_text('rm -rf /\n')
    env = {**os.environ, 'HW_DANGEROUS_PATTERNS_FILE': str(patterns)}
    payload = {'tool_name': 'apply_patch', 'tool_input': {'command': 'rm -rf /'}}
    p = subprocess.run(['bash', str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env)
    assert p.returncode == 0


@pytest.mark.parametrize('raw', ['{', '{}', '{"toolCall":{}}', '{"toolCall":{"name":"run_command","args":{}}}',
                                 '{"toolCall":{"name":"run_command","args":{"CommandLine":7}}}'])
def test_agy_malformed_shell_input_fails_closed(raw):
    p = subprocess.run(['bash', str(HOOK), 'antigravity'], input=raw, text=True, capture_output=True)
    assert p.returncode == 0
    assert json.loads(p.stdout)['decision'] == 'deny'


@pytest.mark.parametrize("mode,field", [("cursor", "permission"), ("antigravity", "decision")])
@pytest.mark.parametrize("command,decision", [("rm -rf /", "deny"), ("pwd", "allow")])
def test_explicit_modes_with_repo_patterns(tmp_path, mode, field, command, decision):
    env = {**os.environ, "HOME": str(tmp_path)}
    env.pop("HW_DANGEROUS_PATTERNS_FILE", None)
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}} if mode == "antigravity" else {"command": command}
    p = subprocess.run(["bash", str(HOOK), mode], input=json.dumps(payload), text=True, capture_output=True, env=env)
    assert p.returncode == 0 and json.loads(p.stdout)[field] == decision
