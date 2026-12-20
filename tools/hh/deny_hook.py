"""PreToolUse hook for H_H turns: second layer behind the --allowedTools allowlist.

Threat model (work authority): the security boundary is the credential-less,
isolated OS uid hh-support plus the dispatcher's bundle import (the only path
to GitHub). Work authority allows only file tools under --root and a strict
git allowlist — no interpreter or package manager.

The primary control is the allowlist passed to claude per authority
(orchestrator.allowed_tools). This hook independently rejects, for Bash:

- any command whose first word is not in the authority's first-word allowlist
  (after shlex parsing; `s''sh` parses to `ssh` and still fails the ban list,
  but quoting inside words is banned outright before parsing anyway);
- all git invocations and gh arguments outside the restricted read shapes;
- hostile shell shapes: quotes inside a word (`s''sh`), any `$`, backslash,
  backticks, `eval`, unparseable quoting;
- the forbidden words themselves (ssh/scp/rsync/sudo/hw-secrets/infisical/
  prod paths/HW_SECRETS_ALLOW_PROD) anywhere in any tool input.

The gh repo allowlist comes from routes.toml ([github].repos), resolved next
to this file (the hook is its own process: cwd is never trusted). A missing,
empty or invalid config yields an empty allowlist: every gh command is denied.
Loading the config or deciding must never crash the process: any error ends
in the explicit deny decision with exit code 0, so Claude reads the JSON.
A hook that dies with no decision may be read as non-blocking. Task turns
cannot delegate with hw-run into this bot's own repo (BOT_ROOT or below), so
a delegate cannot rewrite the running bot.

No interpreters (python/bash/sh/env/eval) are in any allowlist. The deny
reason names the rule, never the command text: a command may carry a secret.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shlex
import sys
import tomllib
from pathlib import Path

HOOK_PATH = Path(__file__).resolve()
# Parent of tools/hh: the bot's own repo. An hw-run delegation whose --workdir
# lands here (or under it) would give a delegate write access to the running
# bot itself (deny_hook.py, routes.toml).
BOT_ROOT = HOOK_PATH.parents[2]

# The hook runs as its own process: sys.path holds only tools/hh, so the repo
# root (owner of the tools package) is added before the routing import.
sys.path.insert(0, str(HOOK_PATH.parents[2]))


_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{6,10}$")
_CHANNEL_ID_RE = re.compile(r"^[CG][A-Z0-9]{5,15}$")


def _load_extra_denied_hosts(path: Path | None = None) -> tuple[str, ...] | None:
    cfg_path = HOOK_PATH.parent / "fallback_ids.toml" if path is None else path
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    roles_sec = data.get("roles")
    sec_sec = data.get("security")
    if not isinstance(roles_sec, dict) or not isinstance(sec_sec, dict):
        return None
    for key, pattern in (
        ("owner", _USER_ID_RE),
        ("approver", _USER_ID_RE),
        ("site_intake_channel", _CHANNEL_ID_RE),
    ):
        val = roles_sec.get(key)
        if not isinstance(val, str) or not pattern.fullmatch(val):
            return None
    hosts = sec_sec.get("extra_denied_hosts")
    if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) and h.strip() for h in hosts):
        return None
    return tuple(hosts)


_EXTRA_DENIED_HOSTS = _load_extra_denied_hosts()
_FORBIDDEN_WORDS = (
    "ssh", "scp", "rsync", *(_EXTRA_DENIED_HOSTS or ()),
    "hw-secrets", "infisical", "sudo", "HW_SECRETS_ALLOW_PROD",
)
FORBIDDEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(w) for w in _FORBIDDEN_WORDS) + r")(?![a-z0-9])",
    re.IGNORECASE,
)
EVAL_RE = re.compile(r"(?<![A-Za-z0-9_])eval(?![A-Za-z0-9_])")
# A quote squeezed between two non-space characters: s''sh, --format="%h".
INNER_QUOTE_RE = re.compile(r"\S[\"']\S")

# First word of a Bash command, per authority (must mirror ALLOWED_TOOLS).
BASH_FIRST_WORD: dict[str, frozenset[str]] = {
    "task": frozenset({"hw-run", "gh", "hh-say", "hh-read", "hh-ops", "hh-ticket"}),
    "report": frozenset({"hh-say", "hh-read", "hh-ops", "hh-ticket"}),
    # Isolated work turn: local git only — no hw-run, no gh write, no hh tools.
    "work": frozenset({"git"}),
}
# hh-read takes exactly one positional argument — a strict calendar date
# (the read-only day view of the turn's channel) — plus an optional --slot N
# naming which of the turn's trusted channels to read (hh-say semantics).
# Validated here independently of the client: the hook is the boundary the
# model meets, never the client.
HH_READ_DATE_RE = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])")
HH_READ_SLOT_RE = re.compile(r"[1-9]\d{0,1}")  # 1..99, no leading zero
GH_READ_SUBCOMMANDS = frozenset({("pr", "view"), ("pr", "list"), ("pr", "checks"), ("issue", "view"), ("issue", "list")})
# PR-1b round 2, fix 1: the MODEL never writes to GitHub. `gh pr create`
# (and every other write shape) is denied for every authority — the
# DISPATCHER (listener code) owns the git side: bundle hand-off, push, PR.
# Only the read shapes above pass; merge/edit/close/create are absent by
# construction.
# Empty on unreadable/invalid config: -R can never match, every gh command is denied.
# The load happens at import time and must never crash the hook process: a
# crashed hook prints no decision and may be read as non-blocking. Any
# unexpected failure here means an empty allowlist (fail closed).
try:
    from tools.hh.routing import load_github_repos  # noqa: E402
    REPOS = frozenset(load_github_repos())
    ROUTING_FAILED = False
except BaseException:  # fail closed even if an imported module exits
    REPOS = frozenset()
    ROUTING_FAILED = True

# Tool names usable without the Bash checks; anything else is refused.
PLAIN_TOOLS = frozenset({"Read", "Grep", "Glob"})

DENY_REASON = "запрещено политикой H_H: инструменты ограничены списком разрешённых для этого режима"
GLOB_REASON = "запрещено политикой H_H: знаки * ? [ ] { } ( ) вне кавычек запрещены: возьми аргумент в кавычки или напиши путь полностью"


def command(
    authority: str = "task",
    *,
    python: str | None = None,
    hook_path: Path | None = None,
    root: Path | str | None = None,
) -> str:
    exe = python or sys.executable
    path = hook_path or HOOK_PATH
    cmd = f"{exe} {path} --authority {authority}"
    if authority == "work" and root is not None:
        cmd += f" --root {shlex.quote(str(root))}"
    return cmd


def command_argv(
    authority: str = "task",
    *,
    python: str | None = None,
    hook_path: Path | None = None,
    root: Path | str | None = None,
) -> list[str]:
    """The same invocation as command(), as an argv list (preflight probes, tests)."""
    return shlex.split(command(authority, python=python, hook_path=hook_path, root=root))


def _first_word(text: str) -> str | None:
    try:
        words = shlex.split(text)
    except ValueError:
        return None
    return words[0] if words else ""


def _gh_allowed(words: list[str]) -> bool:
    if len(words) < 3 or tuple(words[1:3]) not in GH_READ_SUBCOMMANDS:
        return False
    action = words[2]
    seen: set[str] = set()
    args = iter(words[3:])
    for arg in args:
        if arg in ("-R", "--repo", "--state", "--limit"):
            key = "repo" if arg in ("-R", "--repo") else arg
            value = next(args, None)
            if key in seen or value is None:
                return False
            seen.add(key)
            if key == "repo":
                if value not in REPOS:
                    return False
            elif action != "list":
                return False
            elif key == "--state":
                if value not in ("open", "closed", "merged", "all"):
                    return False
            elif (not value.isascii() or not value.isdigit() or
                  len(value.lstrip("0")) > 2 or not 1 <= int(value.lstrip("0") or "0") <= 50):
                return False
        elif action != "list" and "id" not in seen and arg.isascii() and arg.isdigit():
            seen.add("id")
        else:
            return False
    return "repo" in seen


def _hh_read_allowed(words: list[str]) -> bool:
    """True only for `hh-read DATE`, `hh-read --slot N DATE` and `hh-read --slot=N DATE`.

    A task turn may batch events from several channels, so the read names
    its channel by slot exactly the way hh-say does; the slot is a plain
    1..99 integer and the date a real calendar day. Anything else — extra
    arguments, flags after the date, a zero slot — is denied.
    """
    if not words or words[0] != "hh-read":
        return False
    rest = words[1:]
    if rest and rest[0] == "--slot":
        if len(rest) != 3 or not HH_READ_SLOT_RE.fullmatch(rest[1]):
            return False
        date = rest[2]
    elif rest and rest[0].startswith("--slot="):
        if len(rest) != 2 or not HH_READ_SLOT_RE.fullmatch(rest[0][len("--slot="):]):
            return False
        date = rest[1]
    else:
        if len(rest) != 1:
            return False
        date = rest[0]
    if not HH_READ_DATE_RE.fullmatch(date):
        return False
    try:
        datetime.date.fromisoformat(date)
    except ValueError:
        return False
    return True


def _hh_ops_allowed(words: list[str], authority: str) -> bool:
    """True only for the exact hh-ops operation shapes of the dispatcher contract.

    The ONE registry (tools/hh/ops_registry.py) decides: no regexes are
    duplicated here. The money op `adjust` is not in the registry, so no
    hh-ops command can ever carry it; `propose-adjust` only posts a
    proposal. Task-only ops (restart-self, propose-adjust) are denied for
    the report authority here; sayd checks again on its own.
    """
    from tools.hh import ops_registry

    spec = ops_registry.validate(words[1:])
    if spec is None:
        return False
    return authority == "task" or not spec["task_only"]


def _ticket_allowed(words: list[str]) -> bool:
    """True only for the exact hh-ticket command shape of the ticket contract.

    The ONE registry (tools/hh/ticket_registry.py) decides the shape —
    `create [--slot N] --repo OWNER/NAME`, nothing else: no free-text
    title, no body, no unknown flags. WHICH repo is allowed is a listener
    decision (the [work] repos allowlist, fail closed in sayd), the same
    split hh-ops uses for its dispatcher line. Both triage (report) and
    task turns may create tickets, per the plan.
    """
    from tools.hh import ticket_registry

    return ticket_registry.validate(words[1:]) is not None


def _hw_run_allowed(words: list[str]) -> bool:
    """False only when an hw-run --workdir targets this bot's own repo.

    The root or anything under it is denied (a delegate there could rewrite
    the running bot); everything else stays as before: a missing --workdir
    means hw-run's own turn-dir default, and hw-run itself rejects a
    missing/invalid value.
    """
    args = iter(words[1:])
    for arg in args:
        option, equals, value = arg.partition("=")
        # --w and --wr are ambiguous with --write; --wo is the shortest
        # unambiguous workdir prefix accepted by hw-run's task parser.
        if not (option.startswith("--") and len(option) >= 4 and "--workdir".startswith(option)):
            continue
        if not equals:
            value = next(args, None)
            if value is None:
                return True
        try:
            resolved = Path(value).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        if resolved == BOT_ROOT or BOT_ROOT in resolved.parents:
            return False
    return True


def _has_unquoted_glob(text: str) -> bool:
    # Dollar signs and backslashes are rejected separately, so quotes cannot escape.
    quote = None
    for char in text:
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char in "*?[]{}()":
            return True
    return False


def bash_command_allowed(text: str, authority: str, *, work_root: Path | None = None) -> bool:
    """True only for a shape the allowlist trusts; everything else is denied."""
    if not isinstance(text, str) or not text.strip():
        return False
    if any(part in text for part in ("/proc/", "/sys/", "<", ">", "|", ";", "&", "\n", "\r")):
        return False
    if any(char in text for char in ("$", "`", "\\")) or _has_unquoted_glob(text):
        return False
    if EVAL_RE.search(text) or INNER_QUOTE_RE.search(text):
        return False
    first = _first_word(text)
    if first is None or first not in BASH_FIRST_WORD.get(authority, frozenset()):
        return False
    if first == "gh" and not _gh_allowed(shlex.split(text)):
        return False
    if first == "hw-run" and not _hw_run_allowed(shlex.split(text)):
        return False
    if first == "hh-read" and not _hh_read_allowed(shlex.split(text)):
        return False
    if first == "hh-ops" and not _hh_ops_allowed(shlex.split(text), authority):
        return False
    if first == "hh-ticket" and not _ticket_allowed(shlex.split(text)):
        return False
    if first == "git" and authority == "work" and not _git_work_allowed(shlex.split(text), work_root):
        return False
    return True


_GIT_WORK_SUBCOMMANDS = frozenset({
    "status", "diff", "log", "show", "add", "rm", "mv", "commit", "checkout", "switch",
    "branch", "restore", "reset", "stash", "rev-parse", "ls-files", "grep", "blame",
    "bundle", "config", "clone",
})
# Denied on every work git subcommand (including glued -c… config keys).
_GIT_DENIED_OPTIONS = frozenset({
    "-c", "--config", "--config-env", "--exec", "--upload-pack", "-o",
    "--output", "--output-directory", "--no-index", "--template",
    "--separate-git-dir", "--exec-path", "--git-dir", "--work-tree",
    "--bare", "--shared", "--initial-branch",
})
_GIT_FLAG_ONLY: dict[str, frozenset[str]] = {
    "status": frozenset({"-s", "-b", "-uno", "--porcelain", "--short", "--branch"}),
    "diff": frozenset({
        "--stat", "-u", "-p", "--cached", "--staged", "-M", "-C", "--no-color",
        "-w", "--name-only", "--numstat",
    }),
    "log": frozenset({"--oneline", "--decorate", "--no-decorate", "-1", "--stat"}),
    "show": frozenset({"--stat", "-p", "--no-color"}),
    "add": frozenset({"-u", "-A", "-n", "--dry-run", "--intent-to-add"}),
    "rev-parse": frozenset({"--verify", "-q", "--quiet", "--is-inside-work-tree"}),
}
_GIT_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "log": frozenset({"-n", "--max-count"}),
    "commit": frozenset({"-m", "--message"}),
    "switch": frozenset({"-c", "--create"}),
    "checkout": frozenset({"-b"}),
}
_GIT_PATH_OPERAND_SUBS = frozenset({"status", "diff", "log", "show", "add", "rm", "mv", "restore"})
_GIT_HH_WORK_BRANCH = re.compile(r"^hh/work-[0-9]+$")
_GIT_PLAIN_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_GIT_REV_TOKEN = re.compile(
    r"^(?:HEAD|FETCH_HEAD|MERGE_HEAD|ORIG_HEAD|@[-0-9]+|:[0-3]?|"
    r"[A-Za-z0-9][A-Za-z0-9._/-]*(?:[~^][A-Za-z0-9._/-]+)*|[a-f0-9]{7,40})$",
    re.IGNORECASE,
)


def _resolve_work_path(raw: str, *, cwd: Path, handoff: Path) -> Path | None:
    try:
        path = Path(raw).expanduser()
        resolved = (cwd / path).resolve() if not path.is_absolute() else path.resolve()
        resolved.relative_to(handoff.resolve())
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def _resolve_under_handoff(raw: str, handoff: Path) -> Path | None:
    return _resolve_work_path(raw, cwd=handoff, handoff=handoff)


def _git_denied_option(bare: str) -> bool:
    if bare in _GIT_DENIED_OPTIONS:
        return True
    if bare.startswith("--config") or bare.startswith("--exec") or bare.startswith("--upload-pack"):
        return True
    if bare.startswith("--git-dir") or bare.startswith("--work-tree"):
        return True
    # glued -c… (not -C) and variants like -curl.https://…
    return bare.startswith("-c") and bare != "-C"


def _git_parse_prefix(words: list[str], handoff: Path | None) -> tuple[Path | None, int] | None:
    if handoff is None:
        return None
    handoff_resolved = handoff.resolve()
    cwd = handoff_resolved
    index = 1
    while index < len(words):
        token = words[index]
        if not token.startswith("-") or token == "-":
            break
        bare, sep, val = token.partition("=")
        if bare == "-C":
            path = val if sep else (words[index + 1] if index + 1 < len(words) else None)
            if path is None:
                return None
            resolved = _resolve_work_path(path, cwd=handoff_resolved, handoff=handoff_resolved)
            if resolved is None:
                return None
            cwd = resolved
            index += 1 if sep else 2
            continue
        if bare == "--no-pager":
            index += 1
            continue
        return None
    return cwd, index


def _git_consume_value(args: list[str], index: int, sep: str) -> tuple[str | None, int]:
    if sep:
        return args[index].partition("=")[2] or None, index + 1
    if index + 1 >= len(args):
        return None, index + 1
    return args[index + 1], index + 2


def _git_args_allowed(sub: str, args: list[str]) -> bool:
    flags = _GIT_FLAG_ONLY.get(sub, frozenset())
    value_opts = _GIT_VALUE_OPTIONS.get(sub, frozenset())
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            break
        if not token.startswith("-") or token == "-":
            index += 1
            continue
        bare, sep, glued = token.partition("=")
        if bare in value_opts:
            value, index = _git_consume_value(args, index, sep)
            if sub in ("switch", "checkout") and not _git_new_branch_name_ok(value or ""):
                return False
            if sub == "commit" and not value:
                return False
            if sub in ("log", "status") and value is None:
                return False
            continue
        if bare in flags:
            index += 1
            continue
        if _git_denied_option(bare) or bare == "-C":
            return False
        return False
    return True


def _git_new_branch_name_ok(name: str) -> bool:
    if not name or name.startswith("-"):
        return False
    return bool(_GIT_HH_WORK_BRANCH.fullmatch(name) or _GIT_PLAIN_REF.fullmatch(name))


def _git_work_path_operand_ok(raw: str, *, cwd: Path, handoff: Path) -> bool:
    try:
        resolved = _resolve_work_path(raw, cwd=cwd, handoff=handoff)
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved is not None and ".git" not in resolved.parts


def _git_work_diff_operand_ok(raw: str, *, cwd: Path, handoff: Path) -> bool:
    if ":" in raw and not raw.startswith("/"):
        rev, path = raw.split(":", 1)
        if not _GIT_REV_TOKEN.fullmatch(rev):
            return False
        return _git_work_path_operand_ok(path, cwd=cwd, handoff=handoff)
    if raw.startswith("/") or raw.startswith(".") or "/" in raw or raw == ".":
        return _git_work_path_operand_ok(raw, cwd=cwd, handoff=handoff)
    if _GIT_REV_TOKEN.fullmatch(raw):
        return True
    resolved = _resolve_work_path(raw, cwd=cwd, handoff=handoff)
    if resolved is not None:
        return ".git" not in resolved.parts
    return bool(_GIT_PLAIN_REF.fullmatch(raw))


def _git_work_operands_ok(sub: str, args: list[str], *, cwd: Path, handoff: Path) -> bool:
    if sub not in _GIT_PATH_OPERAND_SUBS:
        return True
    index = 0
    after_sep = False
    while index < len(args):
        token = args[index]
        if token == "--":
            after_sep = True
            index += 1
            continue
        if not after_sep and token.startswith("-") and token != "-":
            bare, sep, _ = token.partition("=")
            flags = _GIT_FLAG_ONLY.get(sub, frozenset())
            value_opts = _GIT_VALUE_OPTIONS.get(sub, frozenset())
            if bare in flags:
                index += 1
                continue
            if bare in value_opts:
                _, index = _git_consume_value(args, index, sep)
                continue
            return False
        checker = _git_work_diff_operand_ok if sub in ("diff", "log", "show") else _git_work_path_operand_ok
        if not checker(token, cwd=cwd, handoff=handoff):
            return False
        index += 1
    return True


def _git_work_allowed(words: list[str], handoff: Path | None) -> bool:
    if not words or words[0] != "git":
        return False
    parsed = _git_parse_prefix(words, handoff)
    if parsed is None:
        return False
    cwd, index = parsed
    if index >= len(words):
        return False
    sub, rest = words[index], words[index + 1:]
    if sub not in _GIT_WORK_SUBCOMMANDS:
        return False
    if not _git_args_allowed(sub, rest):
        return False
    handoff_resolved = handoff.resolve() if handoff is not None else None
    assert handoff_resolved is not None and cwd is not None
    if sub == "clone":
        return _git_work_clone_allowed(rest, handoff_resolved)
    if sub == "config":
        return len(rest) == 2 and rest[0] in ("user.name", "user.email")
    if sub == "bundle":
        return _git_work_bundle_allowed(rest, handoff_resolved, cwd)
    return _git_work_operands_ok(sub, rest, cwd=cwd, handoff=handoff_resolved)


def _git_work_clone_allowed(args: list[str], handoff: Path | None) -> bool:
    if handoff is None or any(part.startswith("-") for part in args):
        return False
    if len(args) != 2:
        return False
    expected = (handoff / "in" / "base.bundle").resolve()
    try:
        source = Path(args[0]).expanduser()
        source = (handoff / source).resolve() if not source.is_absolute() else source.resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if source != expected or not source.is_file():
        return False
    dest = _resolve_under_handoff(args[1], handoff)
    if dest is None:
        return False
    try:
        dest.relative_to((handoff / "out").resolve())
    except ValueError:
        return False
    return True


def _git_work_bundle_allowed(args: list[str], handoff: Path | None, cwd: Path) -> bool:
    if not args:
        return False
    if args[0] == "create":
        if handoff is None or len(args) != 3:
            return False
        dest = _resolve_work_path(args[1], cwd=cwd, handoff=handoff)
        if dest is None:
            return False
        try:
            dest.relative_to((handoff / "out").resolve())
        except ValueError:
            return False
        return bool(args[2])
    if args[0] in ("verify", "list-heads"):
        if handoff is None or len(args) != 2:
            return False
        return _git_work_path_operand_ok(args[1], cwd=cwd, handoff=handoff)
    return False


def _safe_file_input(
    tool_name: str,
    tool_input: dict,
    *,
    work_root: Path | None = None,
) -> bool:
    if work_root is not None:
        return _safe_file_input_under_root(tool_name, tool_input, work_root)
    home = Path.home()
    blocked = [Path("/proc"), Path("/sys"), home / ".config", home / ".ssh", home / ".local/state"]
    turn_dir = os.environ.get("HH_TURN_DIR")
    if turn_dir:
        blocked.append(Path(turn_dir).parent)
    try:
        blocked = [path.resolve() for path in blocked]
        raw = tool_input.get("file_path") if tool_name == "Read" else tool_input.get("path", ".")
        if not isinstance(raw, str) or not raw:
            return False
        path = Path(raw).expanduser().resolve()
        paths = [path]
        if tool_name == "Glob":
            pattern = tool_input.get("pattern")
            if not isinstance(pattern, str) or not pattern:
                return False
            prefix = re.split(r"[*?\[\{]", pattern, maxsplit=1)[0]
            paths.append((path / prefix).resolve())
        return all(not any(candidate == root or root in candidate.parents or
                           (tool_name != "Read" and candidate in root.parents)
                           for root in blocked) for candidate in paths)
    except (OSError, RuntimeError, ValueError):
        return False


def _path_under_work_root(candidate: Path, root: Path) -> bool:
    try:
        resolved = candidate.resolve()
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False
    return ".git" not in resolved.parts


def _safe_file_input_under_root(tool_name: str, tool_input: dict, work_root: Path) -> bool:
    root = work_root.resolve()
    try:
        if tool_name == "Read":
            raw = tool_input.get("file_path")
        else:
            raw = tool_input.get("path", ".")
        if not isinstance(raw, str) or not raw:
            return False
        base = Path(raw).expanduser()
        paths = [root / base if not base.is_absolute() else base]
        if tool_name == "Glob":
            pattern = tool_input.get("pattern")
            if not isinstance(pattern, str) or not pattern:
                return False
            prefix = re.split(r"[*?\[\{]", pattern, maxsplit=1)[0]
            paths.append(paths[0] / prefix)
        return all(_path_under_work_root(candidate, root) for candidate in paths)
    except (OSError, RuntimeError, ValueError):
        return False


def decide(
    tool_name: str,
    tool_input: dict,
    authority: str = "task",
    *,
    work_root: Path | None = None,
) -> str | None:
    if _EXTRA_DENIED_HOSTS is None:
        return "deny"
    if not isinstance(tool_input, dict):
        tool_input = {}
    if tool_name == "Bash":
        text = tool_input.get("command")
        ok = (
            bash_command_allowed(text, authority, work_root=work_root)
            and not FORBIDDEN_RE.search(text)
            and not any(FORBIDDEN_RE.search(word) for word in shlex.split(text))
        )
        return None if ok else "deny"
    if tool_name in PLAIN_TOOLS:
        ok = authority in ("task", "work") and _safe_file_input(
            tool_name, tool_input, work_root=work_root if authority == "work" else None,
        )
        return None if ok else "deny"
    if tool_name in ("Edit", "Write"):
        if authority != "work":
            return "deny"
        raw = tool_input.get("file_path")
        if not isinstance(raw, str) or work_root is None:
            return "deny"
        ok = _safe_file_input_under_root("Read", {"file_path": raw}, work_root)
        return None if ok else "deny"
    # Any other tool (WebFetch, Task, ...) is not on the allowlist.
    return "deny"


def deny_decision(reason: str = DENY_REASON) -> str:
    """The one explicit deny decision the hook ever prints."""
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }, ensure_ascii=False)


def main() -> int:
    reason = DENY_REASON
    try:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--authority", default="task", choices=("task", "report", "work"))
        parser.add_argument("--root", type=Path, default=None)
        args, _ = parser.parse_known_args()
        if ROUTING_FAILED:
            raise RuntimeError("routing initialization failed")
        payload = json.load(sys.stdin)
        if (not isinstance(payload, dict) or not isinstance(payload.get("tool_name"), str)
                or not isinstance(payload.get("tool_input"), dict)):
            raise ValueError("invalid hook input")
        work_root = args.root.expanduser().resolve() if args.root is not None else None
        blocked = decide(
            payload["tool_name"], payload["tool_input"], args.authority, work_root=work_root,
        ) is not None
        text = payload["tool_input"].get("command")
        if blocked and payload["tool_name"] == "Bash" and isinstance(text, str) and _has_unquoted_glob(text):
            reason = GLOB_REASON
    except BaseException:  # fail closed, including argument parsing errors
        blocked = True
    print(deny_decision(reason) if blocked else "{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
