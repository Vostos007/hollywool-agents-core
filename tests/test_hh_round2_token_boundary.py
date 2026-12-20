"""Regression checks for listener process secrets and shell boundaries."""
import os
import subprocess
import sys

import pytest

from tools.hh import config, deny_hook, orchestrator
from hh_fakes import FAKE_APP, FAKE_BOT


def test_given_listener_started_when_same_uid_child_reads_proc_then_permission_denied():
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux procfs and prctl required")
    script = '''
import os, subprocess, sys
from tools.hh import config
config.protect_listener()
config.consume_tokens()
assert "SLACK_BOT_TOKEN" not in os.environ and "SLACK_APP_TOKEN" not in os.environ
child = subprocess.run([sys.executable, "-c", "import sys; open(sys.argv[1], 'rb')", f"/proc/{os.getpid()}/environ"], capture_output=True, text=True)
assert child.returncode != 0 and "PermissionError" in child.stderr, child.stderr
'''
    env = dict(os.environ, SLACK_BOT_TOKEN=FAKE_BOT, SLACK_APP_TOKEN=FAKE_APP)
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_given_shell_metacharacters_or_proc_when_hook_runs_then_denied():
    for text in ["git status /proc/self/environ", "git status /sys/kernel", "git status > /tmp/a", "git status < /tmp/a", "git status | git log", "git status; git log", "git status &", "git status\ngit log"]:
        assert not deny_hook.bash_command_allowed(text, "task"), text


def test_given_protected_paths_when_settings_created_then_read_is_denied():
    denied = orchestrator.settings_for("task")["permissions"]["deny"]
    for path in ("/proc/**", "/sys/**", "~/.config/**", "~/.local/state/hh/**"):
        assert f"Read({path})" in denied
