"""Subprocess regression corpus for shell expansion and real prompt commands."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.hh import deny_hook

BOT_ROOT = Path(__file__).resolve().parents[1]


def invoke(command, authority="task"):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    result = subprocess.run([sys.executable, str(deny_hook.HOOK_PATH), "--authority", authority],
                            input=json.dumps(payload), text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


@pytest.mark.parametrize("command", [
    "gh pr list -R Vostos007/hollywool-agents --state open --limit 50",
    "gh issue list -R Vostos007/hollywool-agents --state open --limit 50",
    "gh pr view 460 -R Vostos007/hollywool-agents",
    "gh pr checks 460 -R Vostos007/hollywool-agents",
    "gh issue view 460 -R Vostos007/hollywool-agents",
    "gh pr view -R Vostos007/hollywool-agents",
    "gh pr checks -R Vostos007/hollywool-agents",
    "gh issue view -R Vostos007/hollywool-agents",
    'hw-run task --agent pi "Реализуй задачу"',
    'hw-run task "почему (так)?"',
    'hw-run task --agent pi --model deepseek-flash --effort low "Почему упал CI? Проверь [логи] и {шаги}*"',
    "hw-run task --agent pi --model deepseek-flash --effort low 'вопрос с ? и * в одинарных кавычках'",
])
def test_given_real_command_when_hook_runs_then_allowed(command):
    """Bug: rejecting quoted shell metacharacters breaks ordinary bot commands."""
    assert invoke(command) == {}


@pytest.mark.parametrize("command", [
    'hh-say "Готово: проверено [тестами]"',
    "hh-say --file /tmp/turn/report.txt",
    "hh-read 2026-10-30",
])
@pytest.mark.parametrize("authority", ["task", "report"])
def test_given_report_command_when_hook_runs_then_allowed(command, authority):
    assert invoke(command, authority) == {}


@pytest.mark.parametrize("command", [
    "gh pr list -R Vostos007/hollywool-agents --json number",
    "gh pr list -R Vostos007/hollywool-agents -q number",
    "gh issue list -R Vostos007/hollywool-agents --search bug",
    "ls", "cat tools/hh/routes.toml", "git status",
])
def test_given_disallowed_command_when_hook_runs_then_existing_reason(command):
    result = invoke(command)["hookSpecificOutput"]
    assert result["permissionDecision"] == "deny"
    assert result["permissionDecisionReason"] == deny_hook.DENY_REASON


@pytest.mark.parametrize("command", [
    f"hw-run task --task-mode implementation --workdir {BOT_ROOT.parent}/{BOT_ROOT.name[:-1]}? x",
    *[f"hw-run task --workdir {BOT_ROOT.parent}/{BOT_ROOT.name[:-1]}{op}({value}) edit"
      for op, value in [("@", BOT_ROOT.name[-1]), ("+", BOT_ROOT.name[-1]), ("!", "__not_last_char__")]],
    "hw-run task (",
    f"shopt -s extglob\nhw-run task --workdir {BOT_ROOT.parent}/{BOT_ROOT.name[:-1]}@({BOT_ROOT.name[-1]}) edit",
    "hw-run task --workdir /path/hwa-hh-slack-bot-enh-bf270*",
    "hw-run task --workdir /path/hwa-hh-slack-bot-enh-bf270[a]",
    "hw-run task --workdir /path/hwa-hh-slack-bot-enh-bf270{a,}",
    "cat tools/hh/*.toml",
    "gh pr list -R Vostos007/hollywool-agent? ",
    'hw-run task "quoted"?unquoted',
    "hh-say ?", "hh-say *", "hh-say [", "hh-say ]", "hh-say {", "hh-say }",
])
@pytest.mark.parametrize("authority", ["task", "report"])
def test_given_unquoted_expansion_when_hook_runs_then_denied(command, authority):
    """Bug: Bash expands a validated workdir into the protected bot root."""
    result = invoke(command, authority)["hookSpecificOutput"]
    assert result["permissionDecision"] == "deny"
    assert "кавыч" in result["permissionDecisionReason"]
    assert command not in result["permissionDecisionReason"]


def test_given_memory_store_when_opened_then_cwd_mode_is_unchanged(tmp_path, monkeypatch):
    """Bug: in-memory SQLite chmods the caller's current directory."""
    from tools.hh.store import Store

    tmp_path.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    st = Store(Path(":memory:"))
    assert st.claim_event("synthetic")
    assert tmp_path.stat().st_mode & 0o777 == 0o755
