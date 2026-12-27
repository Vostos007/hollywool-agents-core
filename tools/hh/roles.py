"""Roles and cardinal actions for H_H (pure; wired into listener/routing).

Trust boundary, same rule as routing.py: a Slack user id is metadata the
platform verified; message text is not. Role and turn authority come from
verified metadata only, through this module — the single source of
authority for admission. Config is the `[roles]` and `[intake]` sections
of routes.toml; missing or invalid config fails closed (everyone
limited, no intake channels), and no function here ever raises. The
former `[relay]` app allowlist is dead: connector posts are always
ignored and a nonempty `[relay].apps` is rejected at load
(routing.load_routes).

Roles:
* extended — the ids in `[roles] extended` (owner, Svetlana): task authority.
* limited  — every other human and unknown id: read-only ("report")
  authority, whatever the thread text, the model output or the reactions
  say. Asking for an action gets a fixed code-built notice paging Svetlana
  (the approver; never the owner, 17.12.2026); the bot acts only when an
  extended user asks directly.
* ignored  — own identity and every non-human event: no turn. Any Slack
  event carrying `bot_id`, `app_id` or `bot_profile` is a connector/app
  post and is ignored BEFORE triage, thread replies and enqueue, for every
  profile (plan A6/S9, owner decision: connectors never generate work or
  replies). `[relay].apps` no longer relaxes this — a nonempty list is a
  config error rejected at load (routing.load_routes). Self identity wins
  first; only explicitly human subtypes without bot markers can gain
  authority from a user id.

No-auto rule (owner decisions 30.10.2026): authority never comes from
text — there is no approved flag, no request state, no consumption path.
ANY message from a task author, a bare «да» or «ОК» included, is their
own ask and runs a normal turn with their own authority (round 2). A
limited author's bare approval word carries no request and starts
nothing (`is_bare_approval`); the listener applies that gate to non-task
authors only.
"""
from __future__ import annotations

import enum
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path

# --- Cardinal actions -------------------------------------------------------
# One list, one place (owner decision 30.10). A limited user asking for any
# of these keeps the read-only "report" authority; the code posts the fixed
# notice instead of acting.
CARDINAL_ACTIONS: tuple[str, ...] = (
    "изменение кода (реализация hw-run, коммиты, PR)",
    "изменение данных",
    "изменение настроек и конфигурации",
    "любые действия на prod или deploy",
    "начисление или списание баллов и денег",
    "данные клиентов",
    "всё, что выходит за «получить и разобрать отчёт»",
)


class Role(enum.StrEnum):
    """StrEnum: compares equal to the plain strings callers store in config."""

    EXTENDED = "extended"
    LIMITED = "limited"
    IGNORED = "ignored"


# --- Config readers: every one fails closed ---------------------------------

# Slack user ids: U (human/bot user) or W (enterprise user), then the id body.
# An entry that does not match invalidates the whole list, not just itself.
USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{6,10}$")
# Intake channels are real channels or groups; DMs are always accepted anyway.
CHANNEL_ID_RE = re.compile(r"^[CG][A-Z0-9]{5,15}$")

# Slack message subtypes for human-authored content, not lifecycle events.
HUMAN_SUBTYPES = frozenset({"thread_broadcast", "file_share", "me_message"})


def is_content_message(event: object) -> bool:
    """True only for a message whose subtype may carry request content.

    A plain message (no subtype) and human content subtypes count. Works on junk input
    and never raises — one rule for the live path and the catch-up path.
    """
    if not isinstance(event, Mapping):
        return False
    subtype = event.get("subtype")
    return subtype is None or (isinstance(subtype, str) and subtype in HUMAN_SUBTYPES)
# `[roles] self` accepts bot_id/app_id and the bot's user id in one list.
SELF_ID_RE = re.compile(r"^[UWBA][A-Z0-9]{5,15}$")

FALLBACK_IDS_FILE = Path(__file__).resolve().parent / "fallback_ids.toml"


def _load_fallback_ids(path: Path = FALLBACK_IDS_FILE) -> dict:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(f"missing or invalid fallback_ids.toml at {path}") from exc
    roles_sec = data.get("roles")
    names_sec = data.get("task_author_names")
    sec_sec = data.get("security")
    if (
        not isinstance(roles_sec, dict)
        or not isinstance(names_sec, dict)
        or not isinstance(sec_sec, dict)
    ):
        raise RuntimeError(f"malformed sections in {path}")
    for key, pattern in (
        ("owner", USER_ID_RE),
        ("approver", USER_ID_RE),
        ("site_intake_channel", CHANNEL_ID_RE),
    ):
        val = roles_sec.get(key)
        if not isinstance(val, str) or not pattern.fullmatch(val):
            raise RuntimeError(f"invalid [roles].{key} in {path}")
    hosts = sec_sec.get("extra_denied_hosts")
    if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) and h.strip() for h in hosts):
        raise RuntimeError(f"invalid [security].extra_denied_hosts in {path}")
    return data


FALLBACK_IDS = _load_fallback_ids()
# The owner-approved pair (shipped fallback_ids.toml); the notice falls back to
# them so a broken [roles] config cannot drop the mentions.
DEFAULT_APPROVER_ID = FALLBACK_IDS["roles"]["approver"]
DEFAULT_OWNER_ID = FALLBACK_IDS["roles"]["owner"]
EXTRA_DENIED_HOSTS: tuple[str, ...] = tuple(FALLBACK_IDS["security"]["extra_denied_hosts"])


def _section(config: Mapping, name: str) -> dict:
    section = config.get(name) if isinstance(config, Mapping) else None
    return section if isinstance(section, dict) else {}


def _validated_ids(section: dict, key: str, pattern: re.Pattern[str]) -> frozenset[str]:
    """A non-empty list of well-formed ids, or nothing (fail closed).

    One bad entry rejects the whole list: a typo must not silently widen or
    narrow the allowlist. Mirrors routing.github_repos().
    """
    ids = section.get(key)
    if not isinstance(ids, list) or not ids:
        return frozenset()
    if not all(isinstance(item, str) and pattern.fullmatch(item) for item in ids):
        return frozenset()
    return frozenset(ids)


def extended_ids(config: Mapping) -> frozenset[str]:
    """`[roles] extended`; missing/invalid config means nobody is extended."""
    return _validated_ids(_section(config, "roles"), "extended", USER_ID_RE)


def intake_channels(config: Mapping) -> tuple[str, ...]:
    """`[intake] channels`, config order; missing/invalid config means empty."""
    raw = _section(config, "intake").get("channels")
    if not isinstance(raw, list) or not raw:
        return ()
    if not all(isinstance(item, str) and CHANNEL_ID_RE.fullmatch(item) for item in raw):
        return ()
    if len(set(raw)) != len(raw):
        return ()  # duplicates mean a hand-edited mistake: same rule as github repos
    return tuple(raw)


def is_intake_toplevel(channel: object, config: Mapping) -> bool:
    """True only for a top-level untagged message from an intake channel."""
    return isinstance(channel, str) and channel in intake_channels(config)


def self_ids(config: Mapping) -> frozenset[str]:
    """`[roles] self` — our own bot_id/app_id/user id; broken config = empty."""
    return _validated_ids(_section(config, "roles"), "self", SELF_ID_RE)


def role_of(event: object, config: object) -> Role:
    """Role from verified Slack metadata only; never raises, fails closed.

    Self identities are ignored first. Any event carrying `bot_id`,
    `app_id` or `bot_profile` is a connector/app post and ignored outright
    — the `[relay].apps` allowlist is dead (a nonempty list is rejected at
    load), so no configuration can turn a connector post into a request
    (plan A6/S9). Only absent or explicitly human subtypes without bot
    markers can be resolved using the user id. Unknown human ids are
    limited; unknown provenance is ignored. Broken config never widens
    rights.
    """
    if not isinstance(event, Mapping):
        return Role.LIMITED
    cfg = config if isinstance(config, Mapping) else {}
    mine = self_ids(cfg)
    if any(isinstance(event.get(key), str) and event.get(key) in mine for key in ("user", "bot_id", "app_id")):
        return Role.IGNORED
    subtype = event.get("subtype")
    if any(key in event for key in ("bot_id", "app_id", "bot_profile")) \
            or ("subtype" in event and (not isinstance(subtype, str) or subtype not in HUMAN_SUBTYPES)):
        return Role.IGNORED
    user = event.get("user")
    if isinstance(user, str) and user in extended_ids(cfg):
        return Role.EXTENDED
    return Role.LIMITED


def authority_for(role: object) -> str:
    """Turn authority: extended = task; everything else = report, always.

    Owner decision 30.10.2026 (no-auto): there is no approval input and no
    path from a message to task authority except the verified extended id.
    """
    return "task" if role == Role.EXTENDED else "report"


# --- Code-owned detection of an action ask -----------------------------------

# Only direct requests to change records or move points get a handoff.
# Anything ambiguous stays an investigation; this is never an authority gate.
ACTION_ASK_RE = re.compile(
    r"^\s*(?:пожалуйста[,\s]+)?(?:"
    r"(?:начисли(?:те)?|спиши(?:те)?|верни(?:те)?|перенеси(?:те)?|"
    r"прошу\s+(?:начислить|списать|вернуть|перенести))\s+[^.!?\n]*?\bбалл\w*"
    r"|(?:измени(?:те)?|удали(?:те)?|поправь(?:те)?|исправь(?:те)?|поменяй(?:те)?|"
    r"прошу\s+(?:изменить|удалить|исправить))\s+(?:тестовую\s+)?(?:данные|запись|баланс)"
    r")\b",
    re.IGNORECASE,
)


def asks_for_action(text: object) -> bool:
    """An explicit points/data change request, never just a symptom."""
    return isinstance(text, str) and bool(ACTION_ASK_RE.match(text))


# --- Bare approval words start no turn ---------------------------------------

# In the removed design a whole-message «да»/«ок»/👍 was an approval trigger.
# By owner decisions 30.10.2026 (no-auto, round 2) authority never comes from
# text: a task author's bare word is their own ask and runs a normal turn,
# so this gate applies to non-task authors only — the listener checks the
# authority. A bare approval word from a limited author carries no request
# and starts nothing. Bare «нет» and «отмена» are genuine short answers,
# not approval tokens, and stay normal (read-only) turns.
BARE_APPROVAL_TOKENS = frozenset({
    "да", "ок", "окей", "ok", "okay", "yes", "yep", "+1", "👍",
    "ага", "угу", "согласовано", "согласую", "подтверждаю",
    "делай", "давай", "го", "go",
})
# Trailing/leading punctuation that may hug the token without changing it.
_TOKEN_EDGES = " \t\r\n.,;:!?…\"'«»()-"


def is_bare_approval(text: object) -> bool:
    """True for a whole-message approval word (case- and punctuation-
    tolerant). The listener ignores such a message from a non-task author
    only; a task author's bare word runs a normal turn with their authority.
    """
    if not isinstance(text, str):
        return False
    return text.strip().casefold().strip(_TOKEN_EDGES) in BARE_APPROVAL_TOKENS


def strip_leading_mention(text: object, bot_user: object) -> str:
    """The message text with our own leading `<@bot>` tag removed.

    app_mention events carry the tag inside `text`; a bare «да» behind it
    must still be recognised as one. Junk in, empty string out.
    """
    if not isinstance(text, str):
        return ""
    if isinstance(bot_user, str) and bot_user:
        text = re.sub(rf"^<@{re.escape(bot_user)}>\s*", "", text, count=1)
    return text


_LEADING_USER_TAG_RE = re.compile(r"\s*<@([A-Z0-9]+)(?:\|[^<>]*)?>")


def addresses_someone_else(text: object, bot_user: object) -> bool:
    """The message opens with a tag of another person and never tags the bot.

    Doubt (no text, the bot's own id unknown) is False: the bot still answers.
    """
    if not isinstance(text, str) or not isinstance(bot_user, str) or not bot_user:
        return False
    if _LEADING_USER_TAG_RE.match(text) is None:
        return False
    return re.search(rf"<@{re.escape(bot_user)}(?:\|[^<>]*)?>", text) is None


# --- Fixed notice for a limited user's action ask -----------------------------

def _config_id(config: Mapping, key: str) -> str:
    value = _section(config, "roles").get(key)
    return value if isinstance(value, str) and USER_ID_RE.fullmatch(value) else ""


def approver_id(config: Mapping) -> str:
    """Svetlana's Slack id from `[roles] approver`; "" if config is broken."""
    return _config_id(config, "approver")


def owner_id(config: Mapping) -> str:
    """Owner's Slack id from `[roles] owner`; "" if config is broken."""
    return _config_id(config, "owner")


def message_link(channel: object, ts: object) -> str:
    """Standard archives/p… permalink, or "" for junk input (never raises).

    The workspace-agnostic slack.com/archives form redirects to the right
    workspace; no team domain is stored in config.
    """
    if not isinstance(channel, str) or not CHANNEL_ID_RE.fullmatch(channel):
        return ""
    if not isinstance(ts, str) or not re.fullmatch(r"\d+(\.\d+)?", ts):
        return ""
    return f"https://slack.com/archives/{channel}/p{ts.replace('.', '')}"


# The fixed head of the notice: the listener recognises the notice in a thread
# by it (a reply there answers a cardinal request and is never held back).
ACTION_NOTICE_MARK = "поступил запрос на изменение от участника без права на действия"
# No owner name in any staff-facing text (owner decision 17.12.2026):
# the notice pages Светлану privately; staff see this one plain line.
ACTION_STAFF_TEXT = "Передал Светлане, она решит. Вам ничего делать не надо."


def action_recipients(config: Mapping) -> tuple[str, ...]:
    """The private-notice recipients: the approver ONLY.

    Owner decision 17.12.2026: the bot never DMs the owner. The owner's
    authority (extended ids, his right to give tasks) is untouched — only
    the notification list moved. A misconfigured approver equal to the owner
    id falls back to the built-in approver constant: a broken `[roles]`
    must not reopen an owner DM through the side door.
    """
    owner = owner_id(config)
    candidates = (approver_id(config), DEFAULT_APPROVER_ID)
    for candidate in candidates:
        # The owner id is never a notice recipient (17.12.2026) — in any
        # config, including a broken one. No safe candidate: nobody is
        # DM'd (the caller records the miss and fails visibly).
        if candidate and candidate != owner and candidate != DEFAULT_OWNER_ID:
            return (candidate,)
    return ()


def action_notice_text(config: Mapping, channel: object, ts: object) -> str:
    """Fixed Russian notice for a limited user's action ask — code-built.

    First line carries the literal `<@id>` mention of Svetlana (the
    approver; hh-say caps and reply splitting cut the tail, never the
    head); a missing or invalid `[roles]` id falls back to the built-in
    owner-approved constants, so the mention can never drop out. The owner
    is never mentioned and never DM'd (owner decision 17.12.2026); his
    authority is untouched. The notice quotes no user text at all (Codex
    P2: Slack renders a URL from the request as a live, clickable link —
    sanitising the brackets is not enough): it names nothing but the
    permalink of the original message. The text says the bot will not act
    until an authorized person asks the bot directly; no approval wording
    exists anywhere in it.
    """
    lines = []
    recipients = action_recipients(config)
    if recipients:
        lines.append(f"<@{recipients[0]}>, {ACTION_NOTICE_MARK}.")
    lines.append(
        "Бот его не выполняет и не выполнит по «да», 👍 или любому согласию в чате: "
        "дождёмся, пока уполномоченный человек попросит бота напрямую отдельным сообщением."
    )
    link = message_link(channel, ts)
    if link:
        lines.append(f"Ссылка: {link}")
    return "\n\n".join(lines)
