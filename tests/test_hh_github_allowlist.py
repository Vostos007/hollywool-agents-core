"""GitHub repo allowlist: configured in routes.toml, fails closed, feeds the prompt.

The hook is a separate process: it must load tools/hh/routes.toml relative to
its own package (never the cwd), and any missing, empty or invalid config must
deny every gh command - never fall back to a wider allowlist.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tools.hh import deny_hook, store as store_mod, turns
from tools.hh.routing import ROUTES_FILE, github_repos, load_github_repos, load_routes

SHIPPED_REPOS = github_repos(load_routes(ROUTES_FILE))


def write_routes(tmp_path: Path, body: str, name: str = "routes.toml") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def with_repos(tmp_path: Path, *repos: str) -> Path:
    lines = ", ".join(f'"{repo}"' for repo in repos)
    return write_routes(tmp_path, f"[github]\nrepos = [{lines}]\n")


def test_given_shipped_config_when_loaded_then_lists_exactly_the_four_repos():
    """Bug caught: the allowlist drifting to a second hand-written list.

    Given the shipped tools/hh/routes.toml,
    when the github repos are loaded through the routes loader,
    then they are exactly the four configured repos, in config order.
    """
    assert SHIPPED_REPOS == (
        "Vostos007/hollywool-agents", "Vostos007/Hollywool-Loyalty",
        "Vostos007/hollywool-ru", "Vostos007/hollywool-infra",
    )


def test_given_shipped_config_when_gh_pr_list_then_allowed():
    """Bug caught: the config move silently breaking the normal read path.

    Given the shipped config,
    when a task turn runs `gh pr list -R Vostos007/hollywool-agents --state open`,
    then the hook allows it.
    """
    command = "gh pr list -R Vostos007/hollywool-agents --state open"
    assert deny_hook.decide("Bash", {"command": command}, "task") is None


def test_given_shipped_config_when_gh_pr_create_for_listed_repo_then_denied():
    """PR-1b round 2, fix 1: the MODEL never writes to GitHub — `gh pr create`
    is denied for every authority and every flag set (the DISPATCHER, code,
    pushes the branch and opens the PR); read shapes for listed repos stay
    allowed, merge/close/api exactly as before."""
    command = "gh pr create -R Vostos007/hollywool-agents --head hh/work-7 --title t --body b"
    assert deny_hook.decide("Bash", {"command": command}, "task") == "deny"
    assert deny_hook.decide("Bash", {"command": command}, "report") == "deny"


def test_given_foreign_cwd_with_planted_config_when_hook_runs_then_package_config_wins(tmp_path):
    """Bug caught: the hook resolving routes.toml from the cwd.

    Given a planted routes.toml in the hook's working directory that also
    allows an extra repo,
    when the hook runs with that cwd,
    then the planted repo stays denied and the shipped repo stays allowed:
    the allowlist is read next to the package, not from the cwd.
    """
    (tmp_path / "routes.toml").write_text(
        '[github]\nrepos = ["Vostos007/hollywool-agents", "planted/repo"]\n', encoding="utf-8")

    def hook(command: str) -> dict:
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
        proc = subprocess.run(
            [sys.executable, str(deny_hook.HOOK_PATH), "--authority", "task"],
            input=payload, capture_output=True, text=True, cwd=tmp_path, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    assert hook("gh pr list -R Vostos007/hollywool-agents --state open") == {}
    out = hook("gh pr list -R planted/repo --state open")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("command", [
    "gh pr merge 1 -R Vostos007/hollywool-agents",
    "gh pr close 1 -R Vostos007/hollywool-agents",
    # PR-1b round 2, fix 1: `gh pr create` joins the denied list outright —
    # the model never writes to GitHub, in ANY flag shape.
    "gh pr create --title t --head hh/work-1",
    "gh pr create -R Vostos007/hollywool-agents --title t --draft",
    "gh pr create -R Vostos007/hollywool-agents --head hh/work-7 --base main --title t --body b",
    "gh pr create -R planted/repo --title t",
    "gh api -X POST repos/x/y",
    "gh api -X DELETE repos/x/y",
    "gh api repos/x/y",
    "git push origin main",
    "gh pr list -R Vostos007/hollywool-agents --state open; gh pr merge 1",
    "gh pr list -R Vostos007/hollywool-agents --state open && gh pr merge 1",
    "gh pr list -R $(echo Vostos007/hollywool-agents)",
])
def test_given_write_command_or_hostile_shape_when_checked_then_denied(command):
    """Bug caught: the config move widening the gh rule (writes, gh api, chains).

    Given a write command, `gh api` in any form, or a chained/substituted shape,
    when the hook checks it against the configured repos,
    then it is denied exactly as before the move.
    """
    assert deny_hook.decide("Bash", {"command": command}, "task") == "deny", command


def test_given_temp_config_with_added_repo_when_applied_then_extra_repo_allowed(tmp_path, monkeypatch):
    """Bug caught: adding a repo still requiring a code change.

    Given a temp config that adds Vostos007/extra-repo,
    when it is loaded and applied to the hook,
    then a read command for it is allowed.
    """
    config = with_repos(tmp_path, "Vostos007/hollywool-agents", "Vostos007/extra-repo")
    monkeypatch.setattr(deny_hook, "REPOS", frozenset(load_github_repos(config)))
    command = "gh pr list -R Vostos007/extra-repo"
    assert deny_hook.decide("Bash", {"command": command}, "task") is None


def test_given_temp_config_without_repo_when_applied_then_removed_repo_denied(tmp_path, monkeypatch):
    """Bug caught: a stale repo keeping read access after removal from config.

    Given a temp config that no longer lists Vostos007/hollywool-ru,
    when it is loaded and applied to the hook,
    then a read command for it is denied.
    """
    config = with_repos(tmp_path, "Vostos007/hollywool-agents")
    monkeypatch.setattr(deny_hook, "REPOS", frozenset(load_github_repos(config)))
    command = "gh pr list -R Vostos007/hollywool-ru"
    assert deny_hook.decide("Bash", {"command": command}, "task") == "deny"


@pytest.mark.parametrize("body", [
    "[github]\nrepos = []\n",
    "[defaults]\nim = \"general\"\n",
    "not toml [",
])
def test_given_empty_missing_or_invalid_config_when_loaded_then_every_gh_denied(tmp_path, body, monkeypatch):
    """Bug caught: a broken config falling back to an allow-everything default.

    Given a config with an empty repo list, without the [github] section,
    or with invalid TOML,
    when it is loaded and applied to the hook,
    then there are no repos and even the shipped repo shape is denied.
    """
    config = write_routes(tmp_path, body)
    assert load_github_repos(config) == ()
    monkeypatch.setattr(deny_hook, "REPOS", frozenset(load_github_repos(config)))
    command = "gh pr list -R Vostos007/hollywool-agents --state open"
    assert deny_hook.decide("Bash", {"command": command}, "task") == "deny"


def test_given_missing_config_file_when_loaded_then_no_repos(tmp_path):
    """Bug caught: a missing file raising into a permissive path or crashing the hook.

    Given a path with no routes.toml,
    when the repos are loaded,
    then the result is an empty allowlist (fail closed), not an exception.
    """
    assert load_github_repos(tmp_path / "absent.toml") == ()


@pytest.mark.parametrize("entry", ["a/b c", "../x", "https://github.com/x/y"])
def test_given_invalid_entry_when_validated_then_whole_list_rejected(tmp_path, entry):
    """Bug caught: a malformed repo name slipping into the allowlist.

    Given a config whose list contains an invalid entry among valid ones,
    when it is validated,
    then the whole list is rejected (empty allowlist), not just that entry.
    """
    config = write_routes(tmp_path, f'[github]\nrepos = ["Vostos007/hollywool-agents", "{entry}"]\n')
    assert github_repos(load_routes(config)) == ()


def test_given_non_string_entry_when_validated_then_whole_list_rejected(tmp_path):
    """Bug caught: a wrong-typed value passing validation by accident.

    Given a config list mixing strings with a number,
    when it is validated,
    then the list is rejected outright.
    """
    config = write_routes(tmp_path, '[github]\nrepos = ["Vostos007/hollywool-agents", 42]\n')
    assert github_repos(load_routes(config)) == ()


@pytest.mark.parametrize("command", [
    "", "   ",
    "gh pr foo -R Vostos007/hollywool-agents",
    "GH PR LIST -R Vostos007/hollywool-agents",
    "gh pr list -R Vostos007/hollywool-agents --json title",
    "gh pr list -R Vostos007/hollywool-agents --web",
])
def test_given_boundary_shape_when_checked_then_denied(command):
    """Bug caught: boundary shapes sneaking through during the config move.

    Given an empty command, an unknown gh subcommand, an upper-case gh,
    or extra flags (--json, --web),
    when the hook checks them,
    then each is denied.
    """
    assert deny_hook.decide("Bash", {"command": command}, "task") == "deny", command








class FakePoster:
    def __init__(self):
        self.updates = []
        self.dms = []

    def open_dm(self, user_id):
        return f"D:{user_id}"

    def post(self, channel, text, thread_ts=None, **style):
        self.dms.append((channel, text))
        return "dm.1"

    def post_thread(self, channel, thread_ts, text, **style):
        return "1.0"

    def update(self, channel, ts, text):
        self.updates.append((channel, ts, text))


class PromptSpy:
    def __init__(self):
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": "готово"})


class AuditSpy:
    def __init__(self):
        self.records = []

    def record(self, kind, **fields):
        self.records.append((kind, fields))


def event(n, **over):
    payload = {
        "event_id": f"E{n}", "channel": "C1", "thread_ts": "1.0", "user": "U1",
        "ts": "10.0", "text": f"вопрос {n}", "profile": "general",
        "authority": "task", "ack_ts": f"{n}.1",
    }
    payload.update(over)
    return payload


def make_runner(tmp_path):
    return turns.TurnRunner(
        store=store_mod.Store(tmp_path / "state.db"),
        audit=AuditSpy(),
        poster=FakePoster(),
        state_dir=tmp_path,
        claude=PromptSpy(),
        replies=lambda channel, ts, limit, cursor=None: [],
        now=lambda: 1000.0,
        day=lambda: "2026-11-02",
        bot_user="UBOT",
        socket_path=str(tmp_path / "hh-say.sock"),
        profile_style=lambda profile: {"username": "H_H"},
    )


