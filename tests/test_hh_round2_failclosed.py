"""Codex round-2 return on prev-rev: the hook fails closed on any error.

P1: a hook process that crashes (rc!=0, empty stdout) may be read as
non-blocking, so any exception while loading config or deciding must end in an
explicit deny decision and a blocking exit.
P2: duplicate repo entries (case-insensitive) make the config invalid.
P3: a task turn may delegate with hw-run into the bot's own repo and have the
delegate rewrite the running bot (deny_hook.py, routes.toml); such a --workdir
is denied, everything else about hw-run stays as before.
"""
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tools.hh import deny_hook
from tools.hh.routing import github_repos, load_github_repos, load_routes

HOOK = deny_hook.HOOK_PATH
BOT_ROOT = HOOK.parents[2]


def run_hook(hook_path: Path, command: str) -> subprocess.CompletedProcess:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    return subprocess.run(
        [sys.executable, str(hook_path), "--authority", "task"],
        input=payload, capture_output=True, text=True, timeout=30,
    )


def test_given_non_utf8_config_when_hook_runs_then_denies_and_blocks(tmp_path):
    """Bug caught: a crashed hook process (rc=1, empty stdout) being read as
    non-blocking instead of a deny decision.

    Given a scratch copy of the hook package whose routes.toml is not valid
    UTF-8,
    when the hook runs as its own process and a task turn tries a gh read,
    then the process does not crash: it prints an explicit deny decision and
    exits with a blocking outcome.
    """
    pkg = tmp_path / "tools" / "hh"
    pkg.mkdir(parents=True)
    for name in ("deny_hook.py", "routing.py"):
        shutil.copy2(HOOK.parent / name, pkg / name)
    shutil.copy2(HOOK.parent / "routes.toml", pkg / "routes.toml")
    (pkg / "routes.toml").write_bytes(b"[github]\nrepos = [\"\xff\xfe\x80\"]\n")
    proc = run_hook(pkg / "deny_hook.py", "gh pr list -R Vostos007/hollywool-agents --state open")
    assert proc.returncode in (0, 2), (proc.returncode, proc.stderr)
    decision = json.loads(proc.stdout)
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_given_any_error_while_deciding_when_hook_main_runs_then_explicit_deny_and_blocking_exit(monkeypatch, capsys):
    """Bug caught: an unexpected error inside the decision letting the hook
    die without a decision, so the tool call proceeds.

    Given any exception raised while the hook decides,
    when the hook's main() runs,
    then it prints the explicit deny decision and exits with the hook
    protocol's normal-deny exit code 0.
    """

    def broken(tool_name, tool_input, authority="task"):
        raise RuntimeError("boom")

    monkeypatch.setattr(deny_hook, "decide", broken)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "hh-say hi"}})))
    assert deny_hook.main() == 0
    decision = json.loads(capsys.readouterr().out)
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("repos", [
    ("Vostos007/hollywool-agents", "Vostos007/hollywool-agents"),
    ("Vostos007/hollywool-agents", "vostos007/HOLLYWOOL-AGENTS"),
])
def test_given_duplicate_repos_when_loaded_then_config_is_invalid(repos, tmp_path, monkeypatch):
    """Bug caught: duplicate repo entries (compared case-insensitively)
    passing validation and leaving an ambiguous allowlist active.

    Given a config that lists the same repo twice, differing only by case,
    when it is loaded and applied to the hook,
    then the config counts as invalid: no repos and every gh command denied.
    """
    lines = ", ".join(f'"{repo}"' for repo in repos)
    config = tmp_path / "routes.toml"
    config.write_text(f"[github]\nrepos = [{lines}]\n", encoding="utf-8")
    assert load_github_repos(config) == ()
    assert github_repos(load_routes(config)) == ()
    monkeypatch.setattr(deny_hook, "REPOS", frozenset(load_github_repos(config)))
    command = "gh pr list -R Vostos007/hollywool-agents --state open"
    assert deny_hook.decide("Bash", {"command": command}, "task") == "deny"


@pytest.mark.parametrize("workdir", [
    str(BOT_ROOT),
    str(BOT_ROOT / "tools"),
    str(BOT_ROOT) + "/",
    f"--workdir={BOT_ROOT}",
])
def test_given_hw_run_into_the_bot_repo_when_checked_then_denied(workdir):
    """Bug caught: a task turn delegating with hw-run into the bot's own repo,
    where a delegate with write access could rewrite the running bot
    (deny_hook.py, routes.toml).

    Given an hw-run command whose --workdir is the bot repo root, a path under
    it, the root with a trailing slash, or the root in --workdir= form,
    when the hook checks the command,
    then it is denied.
    """
    prefix = "hw-run task --agent codex --task-mode implementation"
    command = f"{prefix} --workdir {workdir}" if not workdir.startswith("--workdir=") else f"hw-run task --agent codex {workdir} --task-mode implementation"
    assert deny_hook.decide("Bash", {"command": command}, "task") == "deny", workdir


def test_given_symlink_to_the_bot_repo_when_checked_then_denied(tmp_path):
    """Bug caught: the workdir check comparing paths literally, so a symlink
    pointing at the bot repo slipped through.

    Given an hw-run --workdir that is a symlink to the bot repo root,
    when the hook resolves it,
    then the command is denied.
    """
    link = tmp_path / "bot-link"
    link.symlink_to(BOT_ROOT)
    command = f"hw-run task --agent codex --task-mode implementation --workdir {link}"
    assert deny_hook.decide("Bash", {"command": command}, "task") == "deny"


def test_given_hw_run_workdir_elsewhere_when_checked_then_allowed_as_before():
    """Bug caught: the guard over-restricting hw-run.

    Given an hw-run command whose --workdir is outside the bot repo,
    when the hook checks the command,
    then it is allowed exactly as before the guard.
    """
    # The hook resolves paths but does not require the target to exist.
    for workdir in ("/example.invalid/hh-work", "/example.invalid/hh-work/sub"):
        command = f"hw-run task --agent codex --task-mode implementation --workdir {workdir}"
        assert deny_hook.decide("Bash", {"command": command}, "task") is None, workdir


def test_given_hw_run_without_workdir_when_checked_then_unchanged():
    """Bug caught: the guard touching the no-workdir default (the turn dir).

    Given an hw-run command without --workdir,
    when the hook checks the command,
    then it is decided exactly as before the guard.
    """
    command = "hw-run task --agent codex --task-mode implementation"
    assert deny_hook.decide("Bash", {"command": command}, "task") is None
