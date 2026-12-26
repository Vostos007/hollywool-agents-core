"""Orchestrator session machinery for the H_H model turns.

One Claude Code session per profile, authority and Europe/Moscow date; report
sessions also include the author. The first turn uses `--session-id`, later
turns resume it. The model is per turn kind (owner decision 20.11.2026):
read-only report turns run claude-sonnet-5-5, task turns and the wrap-up run
claude-opus-5-5, both at medium effort, dontAsk permission mode, and never
any bypass flag.

Tool access is an ALLOWLIST per authority (finding A2): a task turn may run
hw-run, restricted gh, hh-say and hh-read; a report turn may only use
hh-say and hh-read (posting and the read-only day view).
No interpreter (python, bash, sh, env, eval) is in any allowlist. The argv
--allowedTools list, the --settings permissions.allow list and the PreToolUse
hook all enforce the same allowlist; the hook additionally rejects hostile
shell shapes (quoting inside words, $(...), backticks, eval, hex/octal
escapes, unknown first words) as a second layer.
"""
from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

from tools.hh import config, roles

OWNER_USER_ID = roles.DEFAULT_OWNER_ID
CLAUDE_MODEL = "claude-opus-5-5"          # task turns and the wrap-up
REPORT_MODEL = "claude-sonnet-5-5"       # read-only report turns (cheaper triage)
CLAUDE_EFFORT = "medium"
TURN_TIMEOUT_S = 900
# The busy window one turn publishes for the watchdog: the model timeout
# plus a delivery grace. One definition for both sides — the writer (turns)
# and the reader (watchdog), which clamps the stored value to it.
TURN_BUSY_WINDOW_S = TURN_TIMEOUT_S + 60
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"

SESSION_NAMESPACE = uuid.NAMESPACE_URL

# The allowlist per authority. Justification of every prefix:
# - Read/Grep/Glob: read-only file access for orientation;
# - Bash(hw-run:*): the only way implementation work is delegated (ECC);
# - gh pr view/list/checks: inspect a PR, list PRs, inspect checks. PR-1b
#   round 2, fix 1: the model NEVER writes to GitHub — `gh pr create` is not
#   in any allowlist; the dispatcher (listener code) pushes the item branch
#   and opens the PR itself;
# - gh issue view/list: inspect an issue or list issues. The hook accepts only
#   numeric identifiers and restricted repository/list options, never local paths;
# - Bash(hh-say:*): the only way the model posts to Slack;
# - Bash(hh-read:*): the only way the model reads one calendar day of the
#   turn's channel (read-only; the hook validates the exact DATE shape);
# - Bash(hh-ops:*): read-only ops checks (site/loyalty/MoySklad/journal) via
#   the prod dispatcher — the hook validates the exact operation shape against
#   the ONE ops registry; the money op `adjust` is absent by construction
#   (and denied explicitly below); task turns may only `propose-adjust`.
# - Bash(hh-ticket:*): turn a complaint thread into one code-built GitHub
#   issue (PR-1a) — allowed for triage/report and task turns per the plan;
#   the hook validates the exact shape against the ONE ticket registry and
#   the listener enforces the [work] repos allowlist, the one-ticket-per-
#   thread claim and the no-PII issue body on its own.
# Interpreters and process shapers (python*, bash, sh, env, eval, xargs, nohup,
# setsid, exec) are absent by construction; a test pins that.
ALLOWED_TOOLS: dict[str, list[str]] = {
    "task": [
        "Read", "Grep", "Glob",
        "Bash(hw-run:*)",
        "Bash(gh pr view:*)", "Bash(gh pr list:*)", "Bash(gh pr checks:*)",
        "Bash(gh issue view:*)", "Bash(gh issue list:*)",
        "Bash(hh-say:*)",
        "Bash(hh-read:*)",
        "Bash(hh-ops:*)",
        "Bash(hh-ticket:*)",
    ],
    "report": ["Bash(hh-say:*)", "Bash(hh-read:*)", "Bash(hh-ops:*)", "Bash(hh-ticket:*)"],
    # Work authority: edit sources under the handoff root and git only — no
    # interpreter (tests run on the PR in CI, not in the isolated turn).
    "work": [
        "Read", "Grep", "Glob", "Edit", "Write",
        "Bash(git *)",
    ],
}
WORK_TURN_PYTHON = "/usr/bin/python3"

ALWAYS_DENIED = [
    *(f"{tool}({path}/**)" for tool in ("Read", "Grep", "Glob")
      for path in ("/proc", "/sys", "~/.config", "~/.ssh", "~/.local/state", "~/.local/state/hh")),
    "ssh", "scp", "rsync", *roles.EXTRA_DENIED_HOSTS, "hw-secrets", "infisical", "sudo",
    "Bash(sudo:*)", "Bash(ssh:*)", "Bash(scp:*)", "Bash(rsync:*)", "Bash(hw-secrets:*)",
    "Bash(infisical:*)", *(f"Bash({host}:*)" for host in reversed(roles.EXTRA_DENIED_HOSTS)), "Bash(HW_SECRETS_ALLOW_PROD=*)",
    "Bash(hh-ops adjust:*)",
]
READ_ONLY_DENIED = ["Read", "Grep", "Glob", "Edit", "Write", "NotebookEdit", "BashOutput", "KillShell", "Task"]

BYPASS_FLAGS = ("--dangerously-skip-permissions", "--yolo", "--dangerously-bypass")


def session_id(profile: str, day: str, authority: str = "report") -> str:
    return str(uuid.uuid5(SESSION_NAMESPACE, f"H_H/{profile}/{authority}/{day}"))


def session_exists(session: str) -> bool:
    return any(CLAUDE_PROJECTS.glob(f"*/{session}.jsonl"))


def allowed_tools(authority: str) -> list[str]:
    return list(ALLOWED_TOOLS.get(authority, ALLOWED_TOOLS["report"]))


def denied_tools(authority: str) -> list[str]:
    denied = list(ALWAYS_DENIED)
    if authority == "report":
        denied += READ_ONLY_DENIED
    return denied


def build_argv(
    prompt: str,
    session: str,
    *,
    first: bool,
    authority: str,
    settings_path: str,
    binary: str = "claude",
    model: str | None = None,
    file_only: bool = False,
) -> list[str]:
    for flag in BYPASS_FLAGS:
        if flag in (settings_path, prompt):
            raise ValueError("bypass flags are never allowed in H_H turns")
    argv = [binary, "-p"]
    argv += ["--session-id", session] if first else ["--resume", session]
    if file_only:
        argv += ["--tools", ",".join(_file_tools(authority))]
    argv += [
        "--output-format", "json",
        "--model", model if model is not None else model_for(authority),
        "--effort", CLAUDE_EFFORT,
        "--permission-mode", "dontAsk",
        "--allowedTools", ",".join(_file_tools(authority) if file_only else allowed_tools(authority)),
        "--disallowedTools", ",".join(denied_tools(authority) + (["Bash"] if file_only else [])),
        "--settings", settings_path,
        "--setting-sources", "",
        "--strict-mcp-config",
        prompt,
    ]
    return argv


def model_for(authority: str) -> str:
    """Model per turn kind (owner decision 20.11.2026).

    Report (limited/read-only) turns run the cheaper model; task turns and
    the wrap-up keep claude-opus-5-5. The wrap-up passes authority="report"
    for its tool allowlist but pins CLAUDE_MODEL explicitly, so it stays on
    opus regardless of this mapping.
    """
    return REPORT_MODEL if authority == "report" else CLAUDE_MODEL


def settings_for(authority: str) -> dict:
    """--settings payload: the PreToolUse hook plus the same allow/deny lists as argv."""
    from tools.hh import deny_hook

    return _settings_payload(authority, deny_hook.command(authority))


def _file_tools(authority: str) -> list[str]:
    return [tool for tool in allowed_tools(authority) if not tool.startswith("Bash(")]


def settings_for_work_turn(*, hook_path: Path, handoff_root: Path | str, file_only: bool = False) -> dict:
    """Work-turn settings: published hook on disk, worker-can-run interpreter."""
    from tools.hh import deny_hook

    cmd = deny_hook.command(
        "work", python=WORK_TURN_PYTHON, hook_path=hook_path, root=handoff_root,
    )
    settings = _settings_payload("work", cmd)
    if file_only:
        settings["permissions"]["allow"] = _file_tools("work")
        settings["permissions"]["deny"].append("Bash")
    return settings


def _settings_payload(authority: str, hook_command: str) -> dict:
    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": hook_command}],
                }
            ]
        },
        "permissions": {"allow": allowed_tools(authority), "deny": denied_tools(authority)},
    }


def child_env(
    *,
    base: dict[str, str] | None = None,
    turn_dir: str,
    socket_path: str,
    turn_id: str,
) -> dict[str, str]:
    """Child environment: no Slack token anywhere (finding A3).

    The child learns only where the listener's hh-say socket lives and which
    turn id it is working on; the listener resolves every destination and
    holds the only Slack client.
    """
    env = config.child_env(base)
    env["ALLOW_HEADLESS_AGENT"] = "1"  # owner allowed headless for H_H only
    env["HH_SAY_SOCKET"] = socket_path
    env["HH_TURN_ID"] = turn_id
    env["HH_TURN_DIR"] = turn_dir
    hh_bin = str(Path(__file__).resolve().parent)
    repo_root = str(Path(__file__).resolve().parent.parent.parent)
    env["PATH"] = hh_bin + (":" + env["PATH"] if env.get("PATH") else "")
    env["PYTHONPATH"] = repo_root
    return env


class ClaudeCli:
    """The claude binary boundary: argv built here, execution via subprocess.

    One signature for every caller (turn runner, wrap-up): all keyword-only,
    `turn_dir` doubles as the working directory so a caller cannot forget it.
    """

    def __call__(
        self,
        *,
        prompt: str,
        session_id: str,
        first: bool,
        authority: str,
        settings_path: str,
        env: dict[str, str],
        turn_dir: str = "",
        cwd: str | None = None,
        timeout: int = TURN_TIMEOUT_S,
        model: str | None = None,
    ) -> tuple[int, str, str]:
        argv = build_argv(
            prompt, session_id, first=first, authority=authority,
            settings_path=settings_path, model=model,
        )
        try:
            proc = subprocess.run(
                argv, env=env, cwd=cwd or turn_dir or None,
                capture_output=True, text=True, timeout=timeout, check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            return 124, "", ""
