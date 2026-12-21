import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

SRC_HOOK = Path(__file__).resolve().parents[1] / 'hooks' / 'instructions_check.py'


def _isolated_hook(tmp_path: Path) -> Path:
    repo = tmp_path / 'repo'
    hook = repo / 'hooks' / 'instructions_check.py'
    hook.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SRC_HOOK, hook)
    return hook


def test_agy_session_and_log_override(tmp_path):
    hook = _isolated_hook(tmp_path)
    log = tmp_path / 'custom' / 'hook.log'
    env = {**os.environ, 'HOME': str(tmp_path), 'HW_INSTRUCTIONS_LOG': str(log)}
    p = subprocess.run([sys.executable, str(hook)], input=json.dumps({'hookEventName': 'SessionStart'}), text=True, capture_output=True, env=env)
    assert p.returncode == 0 and json.loads(p.stdout) == {}
    subprocess.run([sys.executable, str(hook)], input='broken', text=True, capture_output=True, env=env, check=True)
    assert 'malformed payload' in log.read_text()


def test_agy_session_metadata_and_format_signal(tmp_path):
    hook = _isolated_hook(tmp_path)
    env = {**os.environ, 'HOME': str(tmp_path), 'HW_INSTRUCTIONS_LOG': str(tmp_path / 'hook.log')}
    env.pop('HW_HOOK_FORMAT', None)
    for payload in ({'conversationId': 'x'}, {'workspacePaths': []}, {'artifactDirectoryPath': 'x'}):
        p = subprocess.run([sys.executable, str(hook)], input=json.dumps(payload), text=True, capture_output=True, env=env)
        assert p.returncode == 0 and json.loads(p.stdout) == {}
    env['HW_HOOK_FORMAT'] = 'antigravity'
    for raw in ('{}', 'broken'):
        p = subprocess.run([sys.executable, str(hook)], input=raw, text=True, capture_output=True, env=env)
        assert p.returncode == 0 and json.loads(p.stdout) == {}


def test_default_xdg_log_and_silent_stdout(tmp_path):
    hook = _isolated_hook(tmp_path)
    env = {**os.environ, 'HOME': str(tmp_path), 'XDG_STATE_HOME': str(tmp_path / 'state')}
    env.pop('HW_INSTRUCTIONS_LOG', None)
    p = subprocess.run([sys.executable, str(hook)], input='broken', text=True, capture_output=True, env=env)
    assert p.returncode == 0 and p.stdout == ''
    assert (tmp_path / 'state' / 'hollywool-agents' / 'instructions-check.log').exists()
