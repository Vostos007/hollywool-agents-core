"""Regression tests for the hook's explicit-deny boundary and argparse prefixes."""
import json
import os
import shutil
import subprocess
import sys

import pytest

from tools.hh import deny_hook

HOOK = deny_hook.HOOK_PATH
ROOT = deny_hook.BOT_ROOT


def invoke(payload, hook=HOOK, env=None):
    return subprocess.run([sys.executable, str(hook), '--authority', 'task'], input=payload,
                          capture_output=True, text=True, timeout=30, env=env)


def output(proc):
    return proc.returncode, json.loads(proc.stdout)


def normal_deny():
    return output(invoke(json.dumps({'tool_name': 'Write', 'tool_input': {}})))


@pytest.mark.parametrize('payload', ['{', 'null', '[]', '{}', '{"tool_name":"Grep"}',
                                    '{"tool_name":"Grep","tool_input":null}',
                                    '{"tool_name":"Grep","tool_input":[]}'])
def test_given_malformed_or_wrong_shape_when_hook_runs_then_explicit_deny(payload):
    """Bug: invalid input was silently allowed or defaulted to an empty input."""
    rc, decision = output(invoke(payload))
    assert (rc, decision) == normal_deny()
    assert decision['hookSpecificOutput']['permissionDecision'] == 'deny'


def test_given_routing_import_crashes_when_hook_runs_then_same_deny(tmp_path):
    """Bug: routing import failures escaped the fail-closed boundary."""
    pkg = tmp_path / 'tools' / 'hh'
    pkg.mkdir(parents=True)
    shutil.copy2(HOOK, pkg / 'deny_hook.py')
    (pkg / 'routing.py').write_text('raise ImportError("synthetic failure")\n')
    payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'hh-say hi'}})
    assert output(invoke(payload, pkg / 'deny_hook.py')) == normal_deny()


def test_given_decision_crashes_when_hook_runs_then_same_deny(tmp_path):
    """Bug: crash denial used rc 2, causing Claude to ignore the JSON."""
    pkg = tmp_path / 'tools' / 'hh'
    pkg.mkdir(parents=True)
    shutil.copy2(HOOK, pkg / 'deny_hook.py')
    (pkg / 'routing.py').write_text('def load_github_repos():\n    raise RuntimeError("synthetic failure")\n')
    payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'hh-say hi'}})
    assert output(invoke(payload, pkg / 'deny_hook.py')) == normal_deny()


@pytest.mark.parametrize('option', ['--wo', '--workdi', '--work', '--workdi='])
def test_given_argparse_workdir_prefix_when_hook_runs_then_denied(option):
    """Bug: abbreviated workdir options bypassed the bot-root guard."""
    separator = '' if option.endswith('=') else ' '
    command = f'hw-run task {option}{separator}{ROOT}'
    proc = invoke(json.dumps({'tool_name': 'Bash', 'tool_input': {'command': command}}))
    assert output(proc) == normal_deny()


def test_given_resolved_bot_paths_when_hook_runs_then_denied(tmp_path):
    """Bug: symlink, dot-dot, relative and home paths can hide the bot root."""
    link = tmp_path / 'link'
    link.symlink_to(ROOT)
    fake_home = tmp_path / 'home'
    fake_home.mkdir()
    (fake_home / 'bot-root').symlink_to(ROOT)
    tilde_env = {**os.environ, 'HOME': str(fake_home)}
    paths = [
        (str(link), None),
        (str(ROOT / 'tools' / '..'), None),
        (os.path.relpath(ROOT), None),
        ('~/bot-root', tilde_env),
    ]
    for path, env in paths:
        proc = invoke(json.dumps({'tool_name': 'Bash', 'tool_input': {'command': f'hw-run task --workdir {path}'}}),
                      env=env)
        assert output(proc) == normal_deny(), path


@pytest.mark.parametrize('option', ['--workdir', '--workd'])
def test_given_workdir_elsewhere_when_hook_runs_then_allowed(option):
    """Bug: the workdir guard must not block paths outside the bot."""
    proc = invoke(json.dumps({'tool_name': 'Bash',
                              'tool_input': {'command': f'hw-run task {option} /example.invalid/hh-work'}}))
    assert output(proc) == (0, {})
