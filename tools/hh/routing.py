"""Classify Slack events without trusting their message contents.

Authority comes from tools/hh.roles ONLY (enh-4b6492-noauto): role_of reads
verified Slack metadata against routes.toml; nothing here grants rights by
itself.
"""
import json
import math
import os
import pwd
import re
import stat
from pathlib import Path

import tomllib

from tools.hh import roles

# Display labels for the task authors in thread context. LABELS ONLY, not
# authority: rights live exclusively in `[roles] extended` via roles.role_of.
TASK_AUTHOR_NAMES = dict(roles.FALLBACK_IDS["task_author_names"])

# routes.toml lives next to this module: every reader resolves it by package,
# never by cwd (the deny hook runs as its own process).
ROUTES_FILE = Path(__file__).resolve().parent / "routes.toml"
SITE_INTAKE_CHANNEL = roles.FALLBACK_IDS["roles"]["site_intake_channel"]

# GitHub owner/name: owner 1-39, name 1-100, both from the alphabets GitHub allows.
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")

# PR-1b (round 4): the only merge gate that exists. Every repo merges by an
# owner-or-Svetlana button; `ci-auto` is deferred and rejected at load.
WORK_GATE = "owner-merge"
# The OS user the dispatcher's work turns run as (sudo -n -u). A plain
# POSIX account name, or the empty string (= unset, fail-closed dark mode).
WORKER_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
# Optional [work] layout roots (absolute paths outside the listener HOME).
_WORK_ROOT_RE = re.compile(r"^/[A-Za-z0-9/_.-]+$")
# Slice 2: the default quiet window (seconds) before a queued work item is
# claimed — no launch while the complaint thread still has fresh human
# messages. [work].quiet_s overrides; 0 disables the window.
WORK_QUIET_S = 1800.0
# Slice 4: the default daily launch budget (actual model runs, retries
# included) and the default open-PR ceiling per repo. [work].daily_cap and
# [work].max_open_prs override; 0 = none/never; broken = the default.
WORK_DAILY_CAP = 4
WORK_MAX_OPEN_PRS = 2


def lead_settings(routes: dict) -> dict:
    """A malformed or incomplete lead section never enables the dispatcher."""
    section = routes.get("lead")
    required = {"enabled", "channels", "daily_cap", "max_steps"}
    if not isinstance(section, dict) or not required <= section.keys() <= required | {"site"}:
        return {"enabled": False}
    channels = section["channels"]
    site = section.get("site")
    if site is not None and not _site_settings(site):
        return {"enabled": False}
    if (type(section["enabled"]) is not bool or not isinstance(channels, list)
            or not channels or not all(isinstance(c, str) and roles.CHANNEL_ID_RE.fullmatch(c) for c in channels)
            or type(section["daily_cap"]) is not int or section["daily_cap"] < 0
            or type(section["max_steps"]) is not int or section["max_steps"] < 1):
        return {"enabled": False}
    return dict(section)


SHOTS_HOST = re.compile(r"[A-Za-z0-9.\-]{1,100}:\d{1,5}")


def _site_settings(site) -> bool:
    """[lead.site]: host and key, plus the optional pair for screenshots of the test site."""
    keys = {"host", "key"}
    return (isinstance(site, dict) and (set(site) == keys or set(site) == keys | {"shots_host"})
            and all(isinstance(site[key], str) for key in keys)
            and ("shots_host" not in site or isinstance(site["shots_host"], str)
                 and SHOTS_HOST.fullmatch(site["shots_host"])))


def with_local_lead(routes: dict, path: Path) -> dict:
    """The lead switch and the site connection live outside the release, which every install
    replaces. No file changes nothing; a file that is broken or not private turns the lead off."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return routes
    except OSError:
        return {**routes, "lead": {}}
    try:
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("lead.toml must be a private regular file")
        with path.open("rb") as source:
            local = tomllib.load(source)
        if not {"enabled"} <= local.keys() <= {"enabled", "site"}:
            raise ValueError("unexpected lead.toml keys")
    except (OSError, ValueError):
        return {**routes, "lead": {}}
    base = routes.get("lead")
    return {**routes, "lead": {**(base if isinstance(base, dict) else {}), **local}}


def lead_owns(store, routes, channel, thread_ts) -> bool:
    settings = lead_settings(routes)
    if not settings["enabled"] or channel not in settings["channels"]:
        return False
    row = store.lead_run(channel, thread_ts)
    return row is not None and row["state"] != "handed_off"


def lead_takes(store, routes, channel, thread_ts) -> bool:
    """Also a thread whose request the coordinator answered and closed: what staff write next is the
    lead's again. Until they do, the case loop keeps watching the issue (`lead_owns` is False)."""
    if lead_owns(store, routes, channel, thread_ts):
        return True
    settings = lead_settings(routes)
    if not settings["enabled"] or channel not in settings["channels"]:
        return False
    row = store.lead_run(channel, thread_ts)
    if row is None:
        return False
    case = store.case(channel, thread_ts)
    return row["external_action"] is None and case is not None and case["state"] == "closed"


def lead_case_open(store, routes, channel, thread_ts) -> bool:
    """A thread the lead handed off while its case is open (#1248): what staff
    write there belongs to that task — a word for its case, never a fresh
    loyalty-intake turn. Once the case closes, `lead_takes` gives the thread
    back to the lead and this is False again. The case loop is what tells the
    coordinator, so only its switch counts: a lead switched off later does not
    take back a handoff already made."""
    from tools.hh import sayd

    if not sayd.case_settings(routes)["enabled"]:
        return False
    row = store.lead_run(channel, thread_ts)
    if row is None or row["state"] != "handed_off":
        return False
    case = store.case(channel, thread_ts)
    return case is not None and case["state"] == "open"


def lead_wrote(row, message) -> bool:
    """A post of the lead itself in this round of the request, not a service answer of the bot."""
    return any(isinstance(block, dict) and str(block.get("block_id")).startswith(f"hh-lead-{row['session_id']}-")
               for block in message.get("blocks") or [])


def lead_awaits_answer(row) -> bool:
    """The bot's last word in the thread was a question (or one is still owed)."""
    return (row is not None and row["state"] not in ("handed_off", "failed")  # a person has the thread since
            and json.loads(row["result"]).get("dialog") == "waiting")


def session_authority(authority: str, user: str) -> str:
    return f"report/{user}" if authority == "report" else authority


def load_routes(path: Path) -> dict:
    with path.open("rb") as source:
        routes = tomllib.load(source)
    # PR-1a (plan A6/S9): the relay app allowlist is dead — connector posts
    # (bot_id/app_id/bot_profile) are ignored before triage for every
    # profile. A nonempty [relay].apps would silently promise behavior the
    # code no longer has, so it is a config error at load: fail closed with
    # a clear message instead of half-applying an owner decision.
    relay = routes.get("relay")
    apps = relay.get("apps") if isinstance(relay, dict) else None
    if isinstance(apps, list) and apps:
        raise ValueError(
            "routes.toml: [relay].apps не пуст — релейные приложения больше не "
            "допускаются: сообщения коннекторов (bot_id, app_id, bot_profile) "
            "игнорируются до триажа; оставьте apps = []"
        )
    # PR-1b: the [work] merge gate. Only owner-merge exists (owner decision
    # 22.11, round 4: «Разбирать всё самому» — every merge is a button of the
    # owner or Svetlana). Any other value (ci-auto deferred with the portal)
    # is a config error at load, never a silently wider gate.
    work = routes.get("work")
    if isinstance(work, dict):
        gate = work.get("gate")
        if gate is not None and gate != WORK_GATE:
            raise ValueError(
                "routes.toml: [work] gate может быть только owner-merge — "
                "автоматических гейтов нет (решение владельца 22.11)"
            )
        worker = work.get("worker_user")
        if worker is not None and not (
            isinstance(worker, str) and (worker == "" or WORKER_USER_RE.fullmatch(worker))
        ):
            raise ValueError(
                "routes.toml: [work] worker_user — имя пользователя ОС "
                "(строчные буквы, цифры, дефис; пустая строка = выключено)"
            )
        for key in ("handoff_root", "runtime_root", "claude_bin"):
            value = work.get(key)
            if value is None or value == "":
                continue
            if not isinstance(value, str) or not _WORK_ROOT_RE.fullmatch(value):
                raise ValueError(
                    f"routes.toml: [work] {key} — абсолютный путь вне HOME слушателя "
                    "(только /, буквы, цифры, /, _, -, .)"
                )
        if isinstance(worker, str) and worker:
            claude = work.get("claude_bin")
            if not isinstance(claude, str) or not _WORK_ROOT_RE.fullmatch(claude):
                raise ValueError(
                    "routes.toml: при включённом worker_user задайте [work] claude_bin "
                    "(абсолютный путь к бинарнику Claude, root-owned, вне HOME слушателя)"
                )
    return routes


def _inside_home(path: Path, home: Path) -> bool:
    try:
        path.resolve().relative_to(home.resolve())
        return True
    except ValueError:
        return False


def _worker_named_acl_write(path: Path, worker_user: str, worker_uid: int) -> bool:
    from tools.hh import workrun

    if not workrun.setfacl_available():
        return False
    raw = workrun.read_acl(workrun.CommandRunner(), path)
    if raw is None:
        return False
    subjects = set(workrun._acl_subjects_for_readback(worker_user, worker_uid))
    if not subjects:
        return False
    for part in raw.splitlines():
        fields = part.strip().split(b":", 2)
        if len(fields) != 3 or fields[0] != b"user":
            continue
        try:
            subj = fields[1].decode()
            perm = fields[2].decode()
        except UnicodeDecodeError:
            continue
        if subj in subjects and "w" in perm:
            return True
    return False


def _worker_writable(path: Path, worker_uid: int, worker_user: str = "") -> bool:
    try:
        info = path.stat()
    except OSError:
        return False
    if info.st_uid == worker_uid:
        return True
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o002:
        return True
    if worker_user and _worker_named_acl_write(path, worker_user, worker_uid):
        return True
    if mode & 0o020:
        try:
            return info.st_gid == pwd.getpwuid(worker_uid).pw_gid
        except KeyError:
            return False
    return False


def validate_work_layout(routes: dict, listener_home: Path) -> None:
    """Fail closed when a configured worker cannot use isolated roots."""
    user = work_worker_user(routes)
    if not user:
        return
    home = listener_home.expanduser().resolve()
    section = routes.get("work")
    if not isinstance(section, dict):
        return
    try:
        worker_uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        worker_uid = None
    for key in ("handoff_root", "runtime_root"):
        raw = section.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        root = Path(raw)
        if _inside_home(root, home):
            raise ValueError(
                f"routes.toml: [work] {key} должен быть вне HOME слушателя ({home})"
            )
        if worker_uid is not None and root.exists() and _worker_writable(
                root, worker_uid, user if isinstance(user, str) else ""):
            raise ValueError(
                f"routes.toml: [work] {key} ({root}) не должен быть доступен на запись "
                f"пользователю {user} (uid {worker_uid})"
            )
    raw_handoff = section.get("handoff_root")
    if not (isinstance(raw_handoff, str) and raw_handoff) and _inside_home(work_handoff_root(routes, home), home):
        raise ValueError(
            "routes.toml: при включённом worker_user задайте [work] handoff_root "
            f"(абсолютный путь вне HOME слушателя {home})"
        )
    if not (isinstance(section.get("runtime_root"), str) and section.get("runtime_root")):
        raise ValueError(
            "routes.toml: при включённом worker_user задайте [work] runtime_root "
            f"(абсолютный путь вне HOME слушателя {home})"
        )
    if work_claude_bin(routes) is None:
        raise ValueError(
            "routes.toml: при включённом worker_user задайте [work] claude_bin "
            f"(абсолютный путь к бинарнику Claude вне HOME слушателя {home})"
        )


def work_repos(routes: dict) -> tuple[str, ...]:
    """Repos hh-ticket may file issues against, from [work].repos, in config order.

    Same fail-closed rule as github_repos(): a missing or empty list, a
    wrong type, one invalid entry or a case-insensitive duplicate rejects
    the whole list. Callers treat an empty tuple as "refuse every repo".
    """
    section = routes.get("work")
    repos = section.get("repos") if isinstance(section, dict) else None
    if not isinstance(repos, list) or not repos:
        return ()
    if not all(isinstance(repo, str) and REPO_NAME_RE.fullmatch(repo) for repo in repos):
        return ()
    if len({repo.casefold() for repo in repos}) != len(repos):
        return ()
    return tuple(repos)


def work_gate(routes: dict) -> str:
    """The [work] merge gate: only owner-merge exists; missing/broken → the same.

    load_routes rejects any other value in a real file, and this accessor
    fail-closes to owner-merge for hand-built dicts too (never a wider gate).
    """
    section = routes.get("work")
    gate = section.get("gate") if isinstance(section, dict) else None
    return gate if gate == WORK_GATE else WORK_GATE


def work_quiet_s(routes: dict) -> float:
    """The quiet window before a queued work item is claimed (slice 2).

    [work].quiet_s in seconds: the item launches only after that long a
    silence since the last HUMAN message in the complaint thread. 0 disables
    the window; a missing, broken, negative or non-finite (inf/nan) value
    falls back to the default (never a tighter window by accident). No
    load-time error: a broken value must not stop the dispatcher's other work.
    """
    section = routes.get("work")
    value = section.get("quiet_s") if isinstance(section, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return WORK_QUIET_S
    if value == 0:
        return 0.0
    try:
        seconds = float(value)
    except OverflowError:  # an integer too large for a float (TOML allows it)
        return WORK_QUIET_S
    return seconds if math.isfinite(seconds) and seconds > 0 else WORK_QUIET_S


def work_daily_cap(routes: dict) -> int:
    """[work].daily_cap: the daily launch budget (slice 4).

    Actual model launches (claims, retries included) per Europe/Paris
    calendar day. 0 = no launches at all; a missing, broken, non-integer
    or negative value falls back to the default (never a wider budget by
    accident). No load-time error: a broken value must not stop the
    dispatcher's other work.
    """
    section = routes.get("work")
    value = section.get("daily_cap") if isinstance(section, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return WORK_DAILY_CAP
    return value


def work_max_open_prs(routes: dict) -> int:
    """[work].max_open_prs: the open bot PR (hh/work-*) ceiling per repo.

    Slice 4: while a repo holds this many open bot PRs (drafts included),
    its queued items wait and spend no attempt. 0 = nothing launches
    (even zero open PRs sit on the ceiling); a missing, broken,
    non-integer or negative value falls back to the default.
    """
    section = routes.get("work")
    value = section.get("max_open_prs") if isinstance(section, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return WORK_MAX_OPEN_PRS
    return value


def work_handoff_root(routes: dict, listener_home: Path | None = None) -> Path:
    """Task-owned hand-off tree; default keeps pre-isolation test behaviour."""
    home = (listener_home or Path.home()).expanduser().resolve()
    section = routes.get("work")
    raw = section.get("handoff_root") if isinstance(section, dict) else None
    if isinstance(raw, str) and raw:
        return Path(raw)
    return home / ".local" / "share" / "hh-workruns"


def work_runtime_root(routes: dict) -> Path | None:
    section = routes.get("work")
    raw = section.get("runtime_root") if isinstance(section, dict) else None
    if isinstance(raw, str) and raw:
        return Path(raw)
    return None


def work_claude_bin(routes: dict) -> Path | None:
    """Fixed Claude binary for work turns ([work].claude_bin); None when unset."""
    section = routes.get("work")
    raw = section.get("claude_bin") if isinstance(section, dict) else None
    if isinstance(raw, str) and raw and _WORK_ROOT_RE.fullmatch(raw):
        return Path(raw)
    return None


def work_worker_user(routes: dict) -> str:
    """The OS user for work turns from [work].worker_user; "" when unset/broken.

    An empty answer means the isolation preflight refuses every launch
    (fail-closed dark mode); it never means "run as the listener".
    """
    section = routes.get("work")
    user = section.get("worker_user") if isinstance(section, dict) else None
    return user if isinstance(user, str) and WORKER_USER_RE.fullmatch(user) else ""


def github_repos(routes: dict) -> tuple[str, ...]:
    """Repos gh may read, from [github].repos, in config order.

    A missing or empty list, a wrong type, one invalid entry, or duplicates
    (compared case-insensitively: gh repo names are case-insensitive) rejects
    the whole list: the result is an empty allowlist (fail closed), never a
    wider default. Callers treat an empty tuple as "deny every gh command".
    """
    section = routes.get("github")
    repos = section.get("repos") if isinstance(section, dict) else None
    if not isinstance(repos, list) or not repos:
        return ()
    if not all(isinstance(repo, str) and REPO_NAME_RE.fullmatch(repo) for repo in repos):
        return ()
    if len({repo.casefold() for repo in repos}) != len(repos):
        return ()
    return tuple(repos)


def load_github_repos(path: Path = ROUTES_FILE) -> tuple[str, ...]:
    """github_repos() of a routes.toml file; an unreadable or broken file means no repos."""
    try:
        return github_repos(load_routes(path))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return ()


def default_profile(routes: dict) -> str:
    """Profile for a bot thread whose channel is not in the route table."""
    defaults = routes.get("defaults") if isinstance(routes.get("defaults"), dict) else {}
    profile = defaults.get("app_mention") or defaults.get("im")
    if isinstance(profile, str) and profile:
        return profile
    return "general"


def admit(event: dict, bot_user: str, routes: dict) -> tuple[str | None, str] | None:
    """(profile or None when the channel is unmapped, authority), or None to ignore.

    An unmapped channel is not a rejection yet: a follow-up in a thread the
    bot already served resolves its profile afterwards. Provenance and role
    come from roles.role_of ONLY — connector/app events (bot_id, app_id,
    bot_profile) are ignored before any triage, and no config can change
    that (a nonempty [relay].apps is rejected at load). Our own user id
    without a bot marker is a loop guard, not an authority decision.
    """
    if event.get("type") not in ("message", "app_mention"):
        return None
    user, channel, ts = (event.get(key) for key in ("user", "channel", "ts"))
    if not all(isinstance(value, str) and value for value in (user, channel, ts, bot_user)):
        return None
    if user == bot_user:
        return None
    role = roles.role_of(event, routes)  # the single source of authority
    if role is roles.Role.IGNORED:
        return None
    if not roles.is_content_message(event):
        return None
    authority = roles.authority_for(role)
    if event["type"] == "app_mention":
        profile = routes["defaults"]["app_mention"]
    elif event.get("channel_type") == "im":
        profile = routes["defaults"]["im"]
    else:
        profile = routes["channels"].get(channel)
    return profile, authority


def classify(event: dict, bot_user: str, routes: dict) -> tuple[str, str] | None:
    admitted = admit(event, bot_user, routes)
    if admitted is None or not admitted[0]:
        return None
    return admitted


def profile_style(routes: dict, profile: str) -> dict:
    """Username/icon for hh-say postings (chat:write.customize)."""
    style = routes.get("profiles", {}).get(profile, {})
    result = {"username": style.get("username", "H_H")}
    if style.get("icon_emoji"):
        result["icon_emoji"] = style["icon_emoji"]
    return result
