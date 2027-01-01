"""sayd: the listener-side endpoint hh-say, hh-read, hh-ops and hh-ticket talk to.

The model never holds a Slack token and never names a channel. hh-say sends
{"turn_id", "text", "slot", "mention_author", "owner_dm", "summary",
"handoff"},
hh-read sends {"turn_id", "read_day"}, hh-ops sends {"turn_id",
"ops_argv"} and hh-ticket sends {"turn_id", "ticket_argv"} over a local
Unix socket (socket 0600
inside a 0700 runtime directory); the LISTENER resolves every destination
from its own trusted state:

- the turn id must exist in the store and be open (the turn runner and the
  wrap-up register their trusted targets there, and close the entry at turn
  end), and
- an owner_dm request resolves only for the wrap-up authority, and since
  the owner decision of 17.12.2026 its summary goes to the COORDINATOR
  INBOX (tools/hh/inbox.py), never to a DM of any person: task and report
  turns answer in the originating thread, so their owner_dm requests are
  refused with an audited reason, and
- mention_author prepends the mention of the slot's verified author: the
turn runner records each slot author (the Slack user id of that message)
next to the target, and a request for a slot without a recorded author is
refused — no mention id is ever taken from the request.

Extra keys in a request are ignored; an unknown or closed turn id, an out-of
range slot and a failed Slack call are all refused with {"ok": false}. The
text is capped and split here, and every failure is logged by exception type
only.

The read path (hh-read) is read-only for Slack: the channel comes from the
slot's trusted target (never from the request; with several targets the
slot must be given), DMs are refused, the day is revalidated strictly,
nothing is posted, and the only store write is the trusted "this turn read
channel text" mark that keeps the model answer out of the answer cache;
the audit line carries only counts, the channel id and the date — never
message text (customer data may sit in channel messages).
"""
from __future__ import annotations

import atexit
import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import socket
import struct
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from tools.hh import adjust, context, dayread, inbox as inbox_mod, ops_registry, opsrun, reply, roles, route, ticket_registry
from tools.hh.classify import normalize_text
from tools.hh.pii import _phone_candidates, mask_cards, mask_credentials, mask_emails, mask_phones
from tools.hh.roles import message_link
from tools.hh.routing import SITE_INTAKE_CHANNEL, lead_owns, work_repos
from tools.hh.safelog import log_exc
from tools.hh.slack_ops import CHECKING_TEXT as OPS_STAFF_TEXT, SlackError, SlackPostRejected
from tools.hh.watch import SUMMARY_LIMIT

logger = logging.getLogger("hh")

MAX_SAY_CHARS = 16000
clip = reply.clip  # the one clip with the visible marker lives in reply.py
MAX_REQUEST_BYTES = 1 << 20
CONNECTION_TIMEOUT_S = 5
MAX_CONNECTIONS = 4
# Round 5, review finding 2: the bound for joining one handler thread at
# stop; the shutdown of its connection makes a recv()-blocked handler exit
# immediately, so this only caps the wait for a handler already past recv.
HANDLER_JOIN_S = 2.0
# Round 8: the bound for joining the ACCEPT thread at stop. The listening
# socket is shut down before the join, so a blocking accept() returns at
# once and this only caps the wait for an accept loop still starting the
# handlers it already accepted.
ACCEPT_JOIN_S = 2.0
# Round 9, review finding 1: the bounded backoff after a handler
# Thread.start() fails - the loop closes that one connection and keeps
# accepting, and this keeps a persistent failure from spinning it hot.
HANDLER_START_RETRY_S = 0.1
# Round 10, review finding 1: transient accept() errors (fd exhaustion
# among them) are retried in place with a bounded backoff instead of ending
# the accept loop. After ACCEPT_RETRY_LIMIT consecutive failures the loop
# gives up; the finally around it then marks hh-say dead (same flag as
# round 9), so the listener stops beating and exits non-zero instead of a
# silent outage behind a "running" process.
TRANSIENT_ACCEPT_ERRNOS = frozenset((
    errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM,
    errno.ECONNABORTED, errno.EINTR,
))
ACCEPT_RETRY_LIMIT = 50
ACCEPT_RETRY_BACKOFF_S = 0.1
ACCEPT_RETRY_BACKOFF_MAX_S = 1.0


def _join_bounded(thread: threading.Thread, timeout: float) -> None:
    """Join with a bound; a thread whose start() never ran has no joiner."""
    try:
        thread.join(timeout=timeout)
    except RuntimeError:
        pass  # never started, so it cannot be alive either

# A Slack thread ts exactly as Slack prints it (used by hh-say --thread).
THREAD_TS_RE = ops_registry.THREAD_TS_RE

# --- phone masking moved to tools/hh/pii.py (mask_phones) --------------------

NOTICE_PREFIX = "hh-notice:"
TICKET_MARKER_PREFIX = "hh-ticket-key:"


def _quote_reserved_lines(text: str) -> str:
    return "".join(
        f"цитата: {line}" if normalize_text(line).startswith((NOTICE_PREFIX, TICKET_MARKER_PREFIX)) else line
        for line in text.splitlines(keepends=True)
    )


_SLACK_MARKUP_RE = re.compile(r"<[^<>\r\n]*>")
_CASE_LINK_RE = re.compile(
    r"\b(?:https?://|www\.|mailto:|tel:|(?:[\w-]+\.)+(?:xn--[\w-]+|[^\W\d_]{2,})(?![\w-]))\S*",
    re.IGNORECASE,
)
_CASE_CONTACT_LABEL = (
    r"(?:фио|клиент|имя(?:\s+клиента)?|адрес(?:\s+доставки)?|name|client|address|телефон|почта)"
)
_CASE_CONTACT_RE = re.compile(rf"(?iu)({_CASE_CONTACT_LABEL})\s*[:=]\s*([^\r\n]*)")
# «Телефон: рамка 358×520 px»: a picture size for phones, not a phone number.
# Only these words may stand around the sizes; anything else is masked whole.
_PICTURE_SIZE_RE = re.compile(r"(?i)(?<![^\W_])[0-9]{1,4} {0,3}[×xх] {0,3}[0-9]{1,4}(?![0-9×xх])")
_PICTURE_RATIO_RE = re.compile(r"(?<![^\W_])[0-9]{1,2}(?:[.,][0-9])? ?: ?[0-9]{1,2}(?![^\W_])")
_PICTURE_TIMES_RE = re.compile(r"(?i)(?<![^\W_])в [23] раза(?![^\W_])")
_PICTURE_WORDS = frozenset(
    "px пикс пиксель пикселя пикселей рамка размер кадр картинка картинки картинку баннер фото загружай "
    "загружайте примерно около лучше больше тогда она будет чёткой или и до на с для".split()
)


def _only_picture_sizes(value: str) -> bool:
    rest, sizes = _PICTURE_SIZE_RE.subn(" ", value)
    if not sizes or "@" in value:  # a nickname may look like a size
        return False
    rest = _PICTURE_TIMES_RE.sub(" ", _PICTURE_RATIO_RE.sub(" ", rest))
    # Signs name nobody; every word and number left must be a known one.
    return all(word in _PICTURE_WORDS for word in re.findall(r"\w+", rest.casefold()))


def _mask_case_contact(match: re.Match) -> str:
    if match.group(1).casefold() == "телефон" and _only_picture_sizes(match.group(2)):
        return match.group(0)
    return f"{match.group(1)}: [контакт скрыт]"


_OWNER_MENTION_TAIL = r"(?:\|[^>\r\n]+)?>"
CASE_LIMIT = 1500
# A registered issue proves neither assignment nor work in progress.
SITE_DIGEST_ACK = "Задача зарегистрирована."
# A failed call can leave the outcome of issue creation unknown, and the thread's one issue may still
# go to another complaint (#1178 п.5): only what is already true is said, no task is hinted at.
SITE_PENDING_ACK = "Обращение записал."
SITE_QUEUED_ACK = "Добавил обращение в очередь."
# An issue comment starting with this is the answer for staff (tools/hh/cases.py).
REPLY_PREFIX = "hh-reply:"
# Site rows older than this are backlog: a person takes them, no worker turn.
CASES_ENABLED_MARK = "cases:enabled-at"
CASE_REPLY_LIMIT = reply.REPLY_LIMIT - 200


def _owner_id_for_staff_posts(routes: dict | None) -> str:
    return roles.owner_id(routes or {}) or roles.DEFAULT_OWNER_ID


def _strip_owner_mentions(text: str, owner_id: str) -> str:
    """Remove the configured owner's Slack mention tokens; collapse spacing."""
    if not owner_id:
        return text
    return re.sub(rf"[ \t]*<@{re.escape(owner_id)}{_OWNER_MENTION_TAIL}[ \t]*", " ", text, flags=re.IGNORECASE)


def _guard_staff_post_text(text: str, channel: str, routes: dict | None) -> str:
    if isinstance(channel, str) and channel and not channel.startswith("D"):
        return _strip_owner_mentions(text, _owner_id_for_staff_posts(routes))
    return text


# One case per thread, one ack per case: the late ack looks for this mark of the first one.
CASE_ACK_BLOCK = "hh-case-ack"


def _staff_post(poster, routes, channel: str, text: str, *, thread_ts=None, style=None):
    style = style or {}
    return poster.post(channel, _guard_staff_post_text(text, channel, routes), thread_ts=thread_ts, **style)


def _staff_post_thread(poster, routes, channel: str, thread_ts: str, text: str, **style):
    return poster.post_thread(channel, thread_ts, _guard_staff_post_text(text, channel, routes), **style)


def _staff_post_ticket_notice(poster, routes, channel: str, thread_ts: str, text: str, marker: str):
    return poster.post_ticket_notice(
        channel, thread_ts, _guard_staff_post_text(text, channel, routes), marker,
    )


def _owner_digest_item(channel: str, ts: str, who: str, summary: str, *, urgency: str = "today") -> dict:
    return {
        "channel": channel,
        "ts": ts,
        "who": who or "",
        "summary": clip(summary, SUMMARY_LIMIT),
        "permalink": message_link(channel, ts) or "",
        "route": "owner",
        "urgency": urgency,
    }


def _enqueue_owner_digest(store, item: dict, audit=None, *, event: str | None = None) -> None:
    try:
        store.watch_enqueue_item(item, now=time.time())
    except Exception as exc:  # noqa: BLE001 - digest enqueue must not break the caller path
        log_exc(logger, "owner digest enqueue", exc)
        return
    if audit is not None and event is not None:
        audit.record(event, channel=item["channel"], ts=item["ts"], route=item["route"], urgency=item["urgency"])


def _mask_post_text(text: str) -> str:
    """Mask card numbers and quote reserved markers without hiding staff contacts."""
    try:
        return _quote_reserved_lines(mask_cards(text))
    except Exception:  # noqa: BLE001 - send fixed text rather than dropping the post
        return "[сообщение скрыто]"


def mask_case_text(text: str) -> str:
    """Mask contacts and disable Slack links, user and broadcast mentions in untrusted case text."""
    try:
        text = _SLACK_MARKUP_RE.sub("[метка скрыта]", context._sanitize(text))
        text = _CASE_CONTACT_RE.sub(_mask_case_contact, text)
        text = mask_emails(mask_credentials(text))
        text = route.scrub(_CASE_LINK_RE.sub("[ссылка скрыта]", text))
        for _ in range(3):
            text = mask_phones(text)
            if not next(_phone_candidates(text), None):
                return _quote_reserved_lines(text)
        return "[сообщение скрыто]"
    except Exception:  # noqa: BLE001 - do not post the original on redaction failure
        return "[сообщение скрыто]"


def resolve(store, turn_id: str, slot: int | None, owner_dm: bool, mention_author: bool = False,
            targets_limit: int = 64) -> tuple[str, str | None, str | None] | None:
    """The trusted destination and slot author for a request, or None when it
    must be refused.

    A target is [channel, thread_ts] or [channel, thread_ts, author]: the
    third element is the verified Slack author of that slot's message,
    recorded by the turn runner. mention_author is honored only when that
    author exists — there is no other source of mention ids.
    """
    info = store.turn_info(turn_id)
    if not info or info["closed"] or info["authority"] not in ("task", "report", "wrapup"):
        return None
    if info.get("profile") == WATCH_LOCAL_PROFILE:
        # The watch router's local turn only reads (hh-read, hh-ops reads): the router posts
        # the answer itself through its template and guards (review #68 p.4).
        return None
    if owner_dm:
        # Everything but the wrap-up summary stays in the originating thread;
        # an owner DM has no slot author to mention.
        if mention_author or info["authority"] != "wrapup":
            return None
        return ("__owner__", None, None)
    if info["authority"] == "report":
        # r8: a report turn is still ONE thread (r7-C), but each request of
        # the turn registers its own identical target, so several identical
        # targets are the norm; any target outside the turn's single thread
        # (or a malformed one) is refused as before.
        target_threads = set()
        for target in info["targets"]:
            if not (isinstance(target, list) and len(target) >= 2):
                return None
            target_threads.add((target[0], target[1]))
        if len(target_threads) != 1:
            return None
    targets = info["targets"]
    if not isinstance(targets, list) or not targets:
        return None
    if slot is None:
        if len(targets) != 1:
            return None
        slot = 1
    # The limit refuses the out-of-range SLOT, never the whole turn (review
    # r8.5): a backlog turn with more requests than the bound keeps its low
    # slots usable - refusing slot 1 too would silence the entire answer.
    if not isinstance(slot, int) or isinstance(slot, bool) \
            or not 1 <= slot <= min(len(targets), targets_limit):
        return None
    target = targets[slot - 1]
    if not (isinstance(target, list) and len(target) in (2, 3)
            and all(isinstance(part, str) and part for part in target)):
        return None
    author = target[2] if len(target) == 3 else None
    if mention_author and author is None:
        return None
    return (target[0], target[1], author)


OWNER_DM_REFUSED = "owner_dm_outside_wrapup"
# The owner digest of the watch queue (task #65). It is NOT a socket kind:
# only the listener's own digest code (tools/hh/digest.py) calls
# post_watch_digest in-process; any socket request naming it is refused,
# so no model turn can send it through hh-say.
WATCH_DIGEST_KIND = "watch-digest"
# The profile of the watch router's `local` turn (tools/hh/turns.py local_turn): a report
# turn that may read its item's channel but never post, ticket or propose through the socket.
WATCH_LOCAL_PROFILE = "watch-local"
WATCH_DIGEST_REFUSED = "watch_digest_not_allowed"
WATCH_DIGEST_MAX_CHARS = 3000  # one Slack message (reply.REPLY_LIMIT)


# Stage 2 (task #66): one owner question per watch item, the owner DM only,
# in-process like the digest; the socket refuses this kind as well.
OWNER_QUESTION_KIND = "owner-question"


def post_owner_question(poster, owner_id: str, recipient: str, text: str, audit=None):
    """(dm channel, ts) of one owner-DM question, or None; any other recipient is refused."""
    if (not isinstance(owner_id, str) or not owner_id or recipient != owner_id
            or not isinstance(text, str) or not text.strip() or len(text) > WATCH_DIGEST_MAX_CHARS):
        if audit is not None:
            audit.record("say-refused", reason=WATCH_DIGEST_REFUSED, turn_id=OWNER_QUESTION_KIND)
        return None
    try:
        channel = poster.open_dm(owner_id)
        ts = poster.post(channel, _mask_post_text(text), thread_ts=None)
    except Exception as exc:  # noqa: BLE001 - Slack may raise anything
        log_exc(logger, "owner question post", exc)
        return None
    return (channel, ts) if ts else None


def post_owner_thread_reply(poster, owner_id: str, recipient: str, dm_channel: str, thread_ts: str,
                            text: str, audit=None) -> bool:
    """One code-template reply in the thread of an owner-DM question (review #72 p.3, p.9).

    Only the owner's own DM channel (as opened for `owner_id`) and a thread ts
    as Slack prints it; anything else is refused and audited."""
    if (not isinstance(owner_id, str) or not owner_id or recipient != owner_id
            or not isinstance(text, str) or not text.strip() or len(text) > WATCH_DIGEST_MAX_CHARS
            or not isinstance(thread_ts, str) or not THREAD_TS_RE.fullmatch(thread_ts)):
        if audit is not None:
            audit.record("say-refused", reason=WATCH_DIGEST_REFUSED, turn_id=OWNER_QUESTION_KIND)
        return False
    try:
        channel = poster.open_dm(owner_id)
        if channel != dm_channel:
            if audit is not None:
                audit.record("say-refused", reason=WATCH_DIGEST_REFUSED, turn_id=OWNER_QUESTION_KIND)
            return False
        return bool(poster.post(channel, _mask_post_text(text), thread_ts=thread_ts))
    except Exception as exc:  # noqa: BLE001 - Slack may raise anything
        log_exc(logger, "owner thread reply", exc)
        return False


def post_watch_digest(poster, owner_id: str, recipient: str, text: str, audit=None) -> bool:
    """One owner-DM message with a code-built digest text; nothing else is allowed.

    The recipient must be the owner id sayd was started with (from the
    existing config); any other id, an empty or an over-long text is refused
    and audited. Phones and cards are masked as in every post.
    """
    if (not isinstance(owner_id, str) or not owner_id or recipient != owner_id
            or not isinstance(text, str) or not text.strip() or len(text) > WATCH_DIGEST_MAX_CHARS):
        if audit is not None:
            audit.record("say-refused", reason=WATCH_DIGEST_REFUSED, turn_id=WATCH_DIGEST_KIND)
        return False
    try:
        channel = poster.open_dm(owner_id)
        poster.post(channel, _mask_post_text(text), thread_ts=None)
    except Exception as exc:  # noqa: BLE001 - Slack may raise anything
        log_exc(logger, "watch digest post", exc)
        return False
    return True


def _thread_delivered(store, turn_id: str, channel: str, ts: str) -> bool:
    """True when this turn owns that thread: it is one of the turn's own
    targets (the thread the triggering message lives in) or a thread root a
    trusted hh-read delivered for this turn in this channel."""
    info = store.turn_info(turn_id)
    if info:
        for target in info["targets"]:
            if (isinstance(target, list) and len(target) >= 2
                    and target[0] == channel and target[1] == ts):
                return True
    return store.turn_thread_known(turn_id, channel, ts)


def _read_channel(store, turn_id: str, slot) -> tuple[str | None, str | None]:
    """(channel, None) of the slot's trusted target, or (None, refusal reason).

    Reading is allowed for task and report turns only (the wrap-up has no
    channel to read): the target was recorded by the turn runner from an
    admitted event, which is the proof the bot already serves that channel.
    A task turn may batch events from several channels, so the channel is
    the target of the REQUESTED SLOT (hh-say semantics): with one target the
    slot may be omitted, with several it must be given — targets[0] alone
    could name a channel the model never meant. Several targets of ONE
    channel (r8: one target per request of a one-thread turn) keep the
    omission valid: every slot names the same channel.
    """
    info = store.turn_info(turn_id)
    if not info or info["closed"] or info["authority"] not in ("task", "report"):
        return None, "no-turn"
    targets = info["targets"]
    if not isinstance(targets, list) or not targets:
        return None, "no-turn"
    if slot is None:
        first = targets[0] if isinstance(targets[0], list) and targets[0] else None
        if len(targets) != 1 and not (
            first and all(isinstance(t, list) and t and t[0] == first[0] for t in targets)
        ):
            return None, "slot"
        slot = 1
    if not isinstance(slot, int) or isinstance(slot, bool) or not 1 <= slot <= len(targets):
        return None, "slot"
    target = targets[slot - 1]
    if not (isinstance(target, list) and len(target) in (2, 3)
            and all(isinstance(part, str) and part for part in target)):
        return None, "no-turn"
    return target[0], None


def handle_read(store, poster, turn_id: str, request: dict, bot_user: str = "", audit=None,
                budget: dayread.Budget | None = None) -> dict:
    """One hh-read request: fetch one day of the turn's channel, return the
    untrusted block. Read-only for Slack: no posts; the only store write is
    the trusted "this turn read channel text" mark (the runner then keeps
    the answer out of the answer cache) and one audit line without message
    text. One overall time budget bounds the whole fetch."""
    day = request.get("read_day")
    if not dayread.valid_day(day):
        return {"ok": False, "error": "bad-date"}
    channel, refusal = _read_channel(store, turn_id, request.get("slot"))
    if refusal:
        return {"ok": False, "error": refusal}
    if channel.startswith("D"):
        if audit is not None:
            audit.record("day-read-refused", reason="dm", turn_id=turn_id, day=day)
        return {"ok": False, "error": "dm"}
    try:
        result = dayread.collect_day(poster.history, poster.replies, channel, day, bot_user,
                                     budget or dayread.Budget(dayread.READ_BUDGET_S))
    except SlackError:
        return {"ok": False, "error": "slack"}
    except Exception as exc:  # noqa: BLE001 - the day fetch must fail closed, never crash the listener
        log_exc(logger, "hh-read day", exc)
        return {"ok": False, "error": "slack"}
    store.mark_turn_read(turn_id)
    # The delivered thread roots become the turn's --thread allowlist.
    store.record_turn_threads(turn_id, channel, result["threads"])
    if audit is not None:
        audit.record("day-read", turn_id=turn_id, channel=channel, day=day,
                     roots=result["roots"], replies=result["replies"],
                     truncated=result["truncated"])
    return {"ok": True, "block": result["block"]}


def _ops_refused(audit, turn_id: str, argv, reason: str) -> None:
    """One audit line for an ops refusal the registry could not even name.

    The op word travels only when it is a plain short word (never argument
    values — a phone or UUID must not reach the audit), and the reason is
    the fixed failure kind the client sees. Every refusal kind of
    handle_ops leaves exactly one line: bad-op, no-turn, authority,
    not-configured, restart-pending, restart-failed, plus the probe kinds
    of _site_checkout (cap-reached, probe-unavailable, probe-failed,
    probe-timeout) (task hh-ops-dispatcher).
    """
    if audit is None:
        return
    fields = {"reason": reason, "turn_id": turn_id}
    if isinstance(argv, list) and argv and isinstance(argv[0], str):
        word = argv[0]
        if word in ops_registry.OP_NAMES:
            fields["op"] = word
    audit.record("ops-refused", **fields)


def handle_ops(store, ops, turn_id: str, request: dict, audit=None, poster=None, style_fn=None,
               routes: dict | None = None) -> dict:
    """One hh-ops request: run a registry-shaped read op through the listener.

    The operation line never touches a shell: the registry revalidates the
    split words and the runner composes an ssh argv list. The dispatcher's
    output reaches the model only inside an escaped UNTRUSTED_OPS_DATA block;
    the audit line carries the op name, argument kinds (numeric ids and
    durations only, never a UUID or customer value), the exit code and byte
    counts; every REFUSAL leaves an "ops-refused" audit line with the op
    word and the fixed failure kind (bad-op, no-turn, authority,
    not-configured, restart-pending, restart-failed) — a silent
    "not configured" was the 04.12 finding, and it stays impossible. A successful read marks the turn (and its session) as having
    read customer data, so the answer stays out of the answer cache.
    """
    argv = request.get("ops_argv")
    if (not isinstance(argv, list) or not argv
            or not all(isinstance(word, str) and word and "\n" not in word for word in argv)):
        _ops_refused(audit, turn_id, argv, "bad-op")
        return {"ok": False, "error": "bad-op"}
    spec = ops_registry.validate(argv)
    if spec is None:
        _ops_refused(audit, turn_id, argv, "bad-op")
        return {"ok": False, "error": "bad-op"}
    info = store.turn_info(turn_id)
    if not info or info["closed"] or info["authority"] not in ("task", "report"):
        _ops_refused(audit, turn_id, argv, "no-turn")
        return {"ok": False, "error": "no-turn"}
    if spec["task_only"] and info["authority"] != "task":
        _ops_refused(audit, turn_id, argv, "authority")
        return {"ok": False, "error": "authority"}
    if spec["op"] == "restart-self":
        return _restart_self(store, ops, turn_id, spec, audit)
    if spec["op"] == "site-checkout":
        store.mark_turn_read(turn_id)  # live site data: never cache the reply
        return _site_checkout(store, turn_id, spec, audit)
    if spec["op"] in ops_registry.SSH_READ_OPS:
        store.mark_turn_read(turn_id)  # even failures must not cache the reply to a complaint
    if ops is None or not _ops_configured(ops, spec):
        _ops_refused(audit, turn_id, argv, "not-configured")
        return {"ok": False, "error": "not-configured"}
    if spec["op"] == "propose-adjust":
        if poster is None:
            if audit is not None:
                audit.record("adjust-refused", reason="poster", turn_id=turn_id)
            return {"ok": False, "error": "proposal-failed"}
        with store.turn_post_lock(turn_id):
            return _propose_adjust(store, poster, turn_id, spec, audit, style_fn, routes=routes)
    result = ops.ssh(spec["line"])
    block = opsrun.render_block(spec, result)
    reason = opsrun.failure_kind(result)
    if audit is not None:
        audit.record("ops", turn_id=turn_id, op=spec["op"], args=spec["audit"],
                     exit=result["exit"], timeout=result["timeout"], reason=reason,
                     stderr_kind=opsrun.stderr_kind(result),
                     stdout_bytes=len(result["stdout"]), stderr_bytes=len(result["stderr"]))
    return {"ok": True, "block": block, **({"error": reason} if reason else {})}


def _ops_configured(ops, spec):
    # The proposal path checks the money configuration without receiving a
    # money-capable client. Execution still belongs only to Approvals.
    if spec["op"] == "propose-adjust" and isinstance(ops, opsrun.Runner):
        return ops.configured(cls=opsrun.CLS_MONEY)
    return ops.configured()


OPS_ALERT_ATTEMPTS = 3


def _ops_alert_record(fields: list[str]) -> tuple[str, str, list[str]]:
    """(dedupe key, issue title, body lines) of one queued ops alert.

    All fields are code-built words (op name, failure kind, channel/thread
    ids, permalink); the optional complaint excerpt is masked like every
    staff-facing case text before it leaves the listener."""
    channel, thread_ts, op, reason, *complaint = fields
    key = f"ops:{channel}:{thread_ts}:{op}:{reason}"
    title = f"H_H: {op} — {reason}"
    body = [roles.message_link(channel, thread_ts) or f"{channel}/{thread_ts}"]
    if complaint and complaint[0]:
        body.append(mask_case_text(complaint[0])[:300])
    return key, title, body


def _send_ops_owner_alert(store, poster, turn_id, audit=None, inbox=None) -> None:
    """Under the turn lock, record the alert once, even after the turn closes.

    The alert goes to the coordinator inbox (owner decision 17.12.2026):
    never a DM to the owner. The durable ops-alert queue keeps its attempt
    bookkeeping; a submit return means the record sits in the fallback file
    at worst, so the alert is marked delivered to the queue either way."""
    fields = store.take_ops_owner_alert(turn_id, OPS_ALERT_ATTEMPTS)
    if fields is None:
        return
    box = inbox if inbox is not None else inbox_mod.Inbox(gh=None)
    key, title, body = _ops_alert_record(fields)
    try:
        recorded = bool(box.submit(key, title, body))
    except Exception as exc:  # noqa: BLE001 - a failed record must not kill the caller path
        log_exc(logger, "ops alert inbox", exc)
        return
    if recorded:
        store.record_ops_notice(turn_id, staff=False)
    # not recorded (the fallback lock was busy): the queue keeps the alert and
    # the next retry_ops_owner_alerts pass re-submits it.


def notify_site_prompt_failure(store, poster, turn_id, audit, inbox=None) -> None:
    with store.turn_post_lock(turn_id):
        destination = resolve(store, turn_id, 1, False)
        if destination is not None:
            channel, thread_ts, _ = destination
            store.queue_ops_owner_alert(turn_id, [channel, thread_ts, "site-intake.md", "prompt-unavailable"],
                                        OPS_ALERT_ATTEMPTS)
            _send_ops_owner_alert(store, poster, turn_id, audit, inbox=inbox)


def retry_ops_owner_alerts(store, poster, audit=None, inbox=None) -> None:
    try:
        for turn_id in store.pending_ops_owner_alerts(OPS_ALERT_ATTEMPTS):
            with store.turn_post_lock(turn_id):
                _send_ops_owner_alert(store, poster, turn_id, audit, inbox=inbox)
    except Exception as exc:  # noqa: BLE001 - a retry must not stop the listener
        log_exc(logger, "ops alert retry", exc)


def _notify_ops_failure(store, poster, turn_id, argv, reason, audit=None, routes=None,
                        inbox=None) -> bool:
    """Use only the turn's own thread; the failure record goes to the
    coordinator inbox, never to the owner's DM."""
    if not isinstance(argv, list) or not argv or not isinstance(argv[0], str) or argv[0] not in ops_registry.SSH_READ_OPS:
        return False
    with store.turn_post_lock(turn_id):
        info = store.turn_info(turn_id)
        if not info or info["closed"] or info["authority"] not in ("report", "task"):
            return False
        destination = resolve(store, turn_id, 1, False)
        if destination is None:
            return False
        channel, thread_ts, _ = destination
        info_valid = not info["ops_owner_notice"]
        if info_valid:
            store.queue_ops_owner_alert(turn_id, [channel, thread_ts, argv[0], reason], OPS_ALERT_ATTEMPTS)
        sent_to_staff = info["ops_notice"]
        if not sent_to_staff:
            try:
                _staff_post_thread(poster, routes, channel, thread_ts, OPS_STAFF_TEXT)
            except SlackError:
                if audit is not None:
                    audit.record("ops-notice-failed", turn_id=turn_id, destination="thread")
            else:
                store.record_ops_notice(turn_id, staff=True)
                sent_to_staff = True
        if info_valid and not info["ops_owner_notice"]:
            _send_ops_owner_alert(store, poster, turn_id, audit, inbox=inbox)
        return sent_to_staff


def _propose_adjust(store, poster, turn_id: str, spec: dict, audit=None, style_fn=None, now=time.time,
                    routes=None) -> dict:
    """Post the code-built proposal with its buttons and store it pending; never executes.

    The destination follows the hh-say rules (slot target, or a --thread the
    turn owns or a trusted read delivered) and must be a channel thread, not
    a DM. op_id and fingerprint are made here; the listener alone executes
    after an approver clicks the button (tools/hh/approvals.py). The row is
    reserved (not approvable, older live ones void) before the post and turns
    pending only with its Slack ts, so a click binds to a message the store holds.
    """
    destination = resolve(store, turn_id, spec["slot"], False)
    if destination is None or destination[0].startswith("D"):
        if audit is not None:
            audit.record("adjust-refused", reason="destination", turn_id=turn_id)
        return {"ok": False, "error": "thread"}
    channel, thread_ts, _ = destination
    if spec["thread"] is not None:
        if not _thread_delivered(store, turn_id, channel, spec["thread"]):
            if audit is not None:
                audit.record("adjust-refused", reason="thread_unknown", turn_id=turn_id)
            return {"ok": False, "error": "thread"}
        thread_ts = spec["thread"]
    data = spec["proposal"]
    op_id = str(uuid.uuid4())
    fingerprint = adjust.fingerprint(op_id=op_id, channel=channel, thread_ts=thread_ts, **data)
    try:
        info = store.turn_info(turn_id)
        style = style_fn(info["profile"]) if style_fn and info else {}
    except Exception:  # noqa: BLE001 - presentation must never fail the post
        style = {}
    created = now()
    voided = store.reserve_adjust_proposal({
        "op_id": op_id, "fingerprint": fingerprint, "payload": data, "channel": channel,
        "thread_ts": thread_ts, "proposer_turn": turn_id,
        "created_at": created, "expires_at": created + adjust.APPROVAL_TTL_S,
    })
    if audit is not None:
        for old in voided:
            audit.record("adjust-void", op_id=old, reason="superseded", by=op_id)
    try:
        proposal_ts = poster.post_proposal(
            channel, thread_ts,
            _guard_staff_post_text(adjust.proposal_text(data, op_id), channel, routes),
            op_id, **style,
        )
    except Exception as exc:  # noqa: BLE001 - Slack may raise anything
        log_exc(logger, "adjust proposal post", exc)
        proposal_ts = None
    if adjust.ts_key(proposal_ts) is None:
        store.void_adjust_proposal(op_id)
        return {"ok": False, "error": "proposal-failed"}
    if not store.activate_adjust_proposal(op_id, proposal_ts):
        if audit is not None:
            audit.record("adjust-refused", reason="void-before-store", op_id=op_id, turn_id=turn_id)
        return {"ok": False, "error": "proposal-void"}
    store.count_turn_post(turn_id)
    if audit is not None:
        audit.record("adjust-propose", op_id=op_id, fp=fingerprint[:12], turn_id=turn_id,
                     channel=channel, thread_ts=thread_ts, proposal_ts=proposal_ts, reason=data["reason"])
    return {"ok": True, "note": (
        f"предложение опубликовано, код операции {adjust.short_code(op_id)}. Выполнит его код, когда "
        "Светлана или другой уполномоченный нажмёт кнопку «Подтвердить»; пока предложение не сменилось на результат, "
        "баллы не менялись")}


def _restart_self(store, ops, turn_id: str, spec: dict, audit=None) -> dict:
    """Schedule the listener's own restart (task authority, never ssh).

    One scheduling at a time: the store claim refuses a second request while
    a restart is already pending; a failed systemd-run call gives the claim
    back so a retry is possible.
    """
    if ops is None:
        if audit is not None:
            audit.record("ops-refused", reason="not-configured", turn_id=turn_id, op=spec["op"])
        return {"ok": False, "error": "not-configured"}
    if not store.claim_restart():
        if audit is not None:
            audit.record("ops-restart-refused", reason="pending", turn_id=turn_id)
        return {"ok": False, "error": "restart-pending"}
    outcome = ops.restart_self()
    if not outcome["ok"]:
        store.release_restart()
        if audit is not None:
            audit.record("ops-restart-failed", turn_id=turn_id, exit=outcome["exit"])
        return {"ok": False, "error": "restart-failed"}
    if audit is not None:
        audit.record("ops-restart", turn_id=turn_id, delay_s=opsrun.RESTART_DELAY_S,
                     unit=opsrun.RESTART_UNIT)
    return {"ok": True, "note": f"перезапуск слушателя запланирован через {opsrun.RESTART_DELAY_S} секунд"}


def _site_checkout(store, turn_id: str, spec: dict, audit=None) -> dict:
    """The site-checkout probe: listener-side, never ssh (task hh-probe).

    Cap first (nothing launches past it), then the subprocess under the
    configured timeout. The result reaches the model only inside an escaped
    UNTRUSTED_OPS_DATA block (page text is data); every run leaves one
    ops-site-checkout audit line with counts, never page text. Fixed
    failures: not-configured, cap-reached, probe-unavailable, probe-failed,
    probe-timeout.
    """
    from tools.hh import site_checkout

    site, city = spec.get("site"), spec.get("city")
    cfg = site_checkout.load_config()
    if cfg is None or site not in cfg["sites"]:
        if audit is not None:
            audit.record("ops-site-checkout", reason="not-configured", turn_id=turn_id, site=site)
        return {"ok": False, "error": "not-configured"}
    if not store.site_checkout_take(site_checkout.today_day(), cfg["daily_cap"]):
        if audit is not None:
            audit.record("ops-site-checkout", reason="cap-reached", turn_id=turn_id, site=site, city=city)
        return {"ok": False, "error": "cap-reached"}
    outcome = site_checkout.run_probe(cfg, site, city)
    if not outcome["ok"]:
        if audit is not None:
            audit.record("ops-site-checkout", reason=outcome["error"], turn_id=turn_id, site=site, city=city)
        return {"ok": False, "error": outcome["error"]}
    result = outcome["result"]
    if audit is not None:
        audit.record("ops-site-checkout", turn_id=turn_id, site=site, city=city,
                     ok=result["ok"], deliveries=len(result["deliveries"]),
                     blocked_submit=result["blocked_submit"],
                     passed_module_ajax=result["passed_module_ajax"],
                     cleanup=result["cleanup"], elapsed_s=result["elapsed_s"])
    fake = {"exit": 0, "stdout": json.dumps(result, ensure_ascii=False).encode("utf-8"),
            "stderr": b"", "timeout": False, "truncated": False}
    return {"ok": True, "block": opsrun.render_block(spec, fake)}


# --- hh-ticket: code-built issues from the trusted trigger record (PR-1a) ---

# Every issue body ends with this code-built line for adoption after a possible write.
TICKET_LABEL = "staff-feedback"
TICKET_NOTICE_MAX_ATTEMPTS = 3
TICKET_ADOPTION_MAX_ATTEMPTS = 3
# Re-create after 3, 6 and 9 clean misses, then about once a day (one pass a minute).
TICKET_FAST_RECREATE_MISSES = 9
TICKET_SLOW_RECREATE_MISSES = 1440
# GitHub may still be filing an issue whose answer was lost: searches closer than this are one.
TICKET_SEARCH_SPACING_S = 50.0
GH_TIMEOUT_S = 40.0
RECONCILE_BUDGET_S = 60.0


class GhRunner:
    """gh in the listener process: always an argv list, never a shell.

    The listener is the only process with gh credentials; hh-ticket clients
    only ask over the socket. `run` composes [binary, *argv] — no shell
    string exists anywhere — with a hard timeout and captured output, so a
    hung gh call cannot pin the request forever. Tests inject a fake with
    the same one-method surface.
    """

    def __init__(self, binary: str = "gh", timeout: float = GH_TIMEOUT_S, run=None) -> None:
        self._binary = binary
        self._timeout = timeout
        self._run = run or subprocess.run

    def run(self, argv: list[str]) -> dict:
        try:
            proc = self._run([self._binary, *argv], capture_output=True, timeout=self._timeout)
        except subprocess.TimeoutExpired:
            return {"exit": 124, "stdout": b"", "stderr": b"", "timeout": True}
        except OSError:
            return {"exit": 1, "stdout": b"", "stderr": b"", "timeout": False}
        return {"exit": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr, "timeout": False}


def ticket_marker(channel: str, thread_ts: str) -> str:
    """The one fixed marker line of this thread's issue (R4-1)."""
    return f"{TICKET_MARKER_PREFIX} {channel}/{thread_ts}"


# R2-1 (Codex round 1, finding 1): one in-process lock per
# (channel, thread_ts) serializes state transitions across requests and
# reconciliation. The identity is the thread, not which turn asked.
_ticket_locks: dict[tuple[str, str], threading.Lock] = {}
_ticket_locks_guard = threading.Lock()


@contextlib.contextmanager
def ticket_thread_lock(channel: str, thread_ts: str):
    """Hold the thread's ticket lock: one creator per (channel, thread_ts)."""
    with _ticket_locks_guard:
        lock = _ticket_locks.setdefault((channel, thread_ts), threading.Lock())
    with lock:
        yield


def _issue_number_from_create(stdout: bytes) -> int | None:
    """Accept only a GitHub CLI issue URL, not arbitrary numeric output."""
    match = re.fullmatch(rb"https://[^/\s]+/[^/\s]+/[^/\s]+/issues/([1-9][0-9]{0,17})", stdout.strip())
    return int(match[1]) if match else None


def _gh_ok(result: dict) -> bool:
    return not result.get("timeout") and result.get("exit") == 0


def _issue_page(gh, endpoint: str, page: int, size: int) -> list | None:
    result = gh.run(["api", f"{endpoint}&per_page={size}&page={page}"])
    if not _gh_ok(result):
        return None
    try:
        items = json.loads(result.get("stdout", b""))
    except ValueError:
        return None
    return items if isinstance(items, list) and len(items) <= size else None


def _ticket_title(row: dict) -> str:
    return f"{TICKET_LABEL}: {row['cls']} {row['channel']}/{row['thread_ts']}"


def _ticket_body(row: dict, *, cases: bool) -> str:
    """The bot knows its own issue by this very text: after a change here a ticket whose create
    is still unconfirmed gets a second issue.

    The "Ссылка" line points at the complaint the case answers (row's trigger_ts, #1178 п.1):
    a case filed for the second complaint of a thread links it, not the thread's first one."""
    channel, thread_ts = row["channel"], row["thread_ts"]
    lines = [f"Репозиторий: {row['repo']}", f"Класс: {row['cls']}"]
    link = message_link(channel, row.get("trigger_ts") or thread_ts)
    if link:
        lines.append(f"Ссылка: {link}")
    if cases:
        lines.append("Взять: назначить себя исполнителем. Готово и проверено: комментарий "
                     f"`{REPLY_PREFIX} текст сотруднику`, потом закрыть задачу, бот сам ответит в треде.")
    return "\n".join([*lines, ticket_marker(channel, thread_ts)])


def _page_matches(items: list, row: dict) -> list[int] | None:
    """Issues whose title and description are, to the letter, what the code writes for this thread.
    Anything else is a person's text, and whose complaint it is about is not guessed."""
    # An issue filed before #1178 links the thread root whichever complaint it answers.
    title, bodies = _ticket_title(row), {_ticket_body(linked, cases=on) for on in (True, False)
                                         for linked in (row, {**row, "trigger_ts": None})}
    numbers = []
    for item in items:
        if not isinstance(item, dict):
            return None
        if "pull_request" in item:  # The REST issues endpoint also lists PRs.
            continue
        number, body = item.get("number"), item.get("body")
        if type(number) is not int or number <= 0 or "body" not in item:
            return None
        if body is not None and not isinstance(body, str):
            return None
        if item.get("title") == title and body in bodies:
            numbers.append(number)
    return numbers


def _own_issues(gh, row: dict) -> set[int] | None:
    """Look for exact matches; None means a read failed.

    By time and not by label: a person may take the label off, and an issue filed
    after the claim was certainly updated after it."""
    since = datetime.fromtimestamp(max(row["claimed_at"] - 3600.0, 0.0), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    endpoint = f"repos/{row['repo']}/issues?since={since}&state=all&sort=created&direction=asc"
    page, size = 1, 100
    numbers: set[int] = set()
    deadline = time.monotonic() + RECONCILE_BUDGET_S
    while True:
        if time.monotonic() > deadline:
            return None  # not read to the end: proves nothing, the caller tries again later
        items = _issue_page(gh, endpoint, page, size)
        if items is None:
            return None
        matches = _page_matches(items, row)
        if matches is None:
            return None
        numbers.update(matches)
        if len(items) < size:
            return numbers
        page += 1


_TICKET_FAILURES = {
    "ambiguous-marker": ("ambiguous", "Найдено несколько задач для этого треда. "
                         "Проверьте их на GitHub. Новую задачу я не создавал."),
    # Only without `[cases]`: with it the ticket is created again.
    "uncertain-not-found": ("failed", "Не удалось проверить, создалась ли задача. "
                            "Проверьте её на GitHub. Повторно задачу я не создавал."),
}


def _fail_ticket(store, row, reason, routes, audit, poster) -> dict:
    channel, thread_ts = row["channel"], row["thread_ts"]
    error, message = _TICKET_FAILURES[reason]
    # A lead handoff already owes its own single staff message; the case loop raises the issue failure.
    notice = not store.site_owner_handoff_claimed((channel, thread_ts, f"{thread_ts}-lead"))
    if store.ticket_failed(channel, thread_ts, reason, now=time.time(),
                           notice_attempts=0 if notice else TICKET_NOTICE_MAX_ATTEMPTS):
        if audit is not None:
            audit.record("ticket-failed", reason=reason, repo=row["repo"],
                         channel=channel, thread_ts=thread_ts)
        if poster is not None and notice:
            _send_ticket_notice(store, poster, routes, audit, channel, thread_ts, message)
    return {"ok": False, "error": error}


_NOTICE_MARKER_LETTERS = str.maketrans("0123456789", "ghijklmnop")


def _notice_marker(channel: str, thread_ts: str) -> str:
    # Letter-only ID so the Slack adapter's phone mask cannot change the marker.
    ticket_id = uuid.uuid5(uuid.NAMESPACE_URL, ticket_marker(channel, thread_ts))
    return f"{NOTICE_PREFIX} ticket " + ticket_id.hex.translate(_NOTICE_MARKER_LETTERS)


def _send_ticket_notice(store, poster, routes, audit, channel, thread_ts, message) -> None:
    """Under the ticket lock, read back any earlier unacknowledged post."""
    attempt = store.claim_ticket_notice(channel, thread_ts, TICKET_NOTICE_MAX_ATTEMPTS)
    if attempt is None:
        return
    fields = {"channel": channel, "thread_ts": thread_ts, "attempt": attempt}
    if audit is not None:
        audit.record("ticket-notice-attempt", **fields)
    marker = _notice_marker(channel, thread_ts)
    try:
        if attempt == 1 or not poster.thread_has_ticket_notice(channel, thread_ts, marker, ""):
            _staff_post_ticket_notice(poster, routes, channel, thread_ts, message, marker)
    except Exception as exc:  # noqa: BLE001 - retry without logging request or exception text
        log_exc(logger, "ticket failure notice", exc)
        if audit is not None:
            audit.record("ticket-notice-failed", **fields)
            if attempt == TICKET_NOTICE_MAX_ATTEMPTS:
                audit.record("ticket-notice-exhausted", **fields)
        return
    store.ticket_notice_delivered(channel, thread_ts)


def retry_ticket_notices(store, poster, routes, audit=None) -> None:
    if poster is None:
        return
    for channel, thread_ts, reason in store.pending_ticket_notices(TICKET_NOTICE_MAX_ATTEMPTS):
        try:
            with ticket_thread_lock(channel, thread_ts):
                _send_ticket_notice(store, poster, routes, audit, channel, thread_ts,
                                    _TICKET_FAILURES[reason][1])
        except Exception as exc:  # noqa: BLE001 - one notice must not kill the pass
            log_exc(logger, "ticket notice retry", exc)


def _create_ticket(store, gh, row, audit, routes, *, again=False) -> dict:
    channel, thread_ts, repo, cls = (row[key] for key in ("channel", "thread_ts", "repo", "cls"))
    if not store.ticket_creating(channel, thread_ts, now=time.time(), again=again):
        return {"ok": False, "error": "exists"}
    result = gh.run(["issue", "create", "--repo", repo, "--title", _ticket_title(row),
                     "--body", _ticket_body(row, cases=case_settings(routes)["enabled"]), "--label", TICKET_LABEL])
    number = _issue_number_from_create(result.get("stdout", b"")) if _gh_ok(result) else None
    if number is None:
        store.ticket_uncertain(channel, thread_ts, now=time.time())
        if audit is not None:
            audit.record("ticket-create-uncertain", repo=repo, channel=channel, thread_ts=thread_ts)
        return {"ok": False, "error": "gh"}
    # R2 fix 5: the enqueue decision is computed BEFORE the commit and rides
    # the SAME transaction — a crash can no longer leave the created ticket
    # without its work item.
    work = _work_decision(store, routes, channel, thread_ts, repo, cls)
    if not store.ticket_created(channel, thread_ts, number, now=time.time(), work=work):
        if store.issue_of_another_thread(repo, number, channel, thread_ts):
            # A person rewrote it for another thread before gh answered: this one gets its own.
            store.ticket_uncertain(channel, thread_ts, now=time.time())
            return {"ok": False, "error": "gh"}
        return {"ok": False, "error": "exists"}
    if audit is not None:
        audit.record("ticket-created", repo=repo, issue=number, cls=cls,
                     channel=channel, thread_ts=thread_ts)
    return {"ok": True, "note": f"создана issue #{number} в {repo}"}


def _settle_ticket(store, gh, row, routes, audit, poster) -> dict:
    """Under the thread lock, only a fresh claim can create."""
    row = {**row, "trigger_ts": _case_trigger(store, row)}  # the issue links and is matched by the complaint it answers
    if row["state"] == "claimed":
        outcome = _create_ticket(store, gh, row, audit, routes)
    else:
        outcome = _adopt_ticket(store, gh, row, routes, audit, poster)
    return outcome


def _case_trigger(store, row: dict) -> str | None:
    """The complaint the thread's case answers; None: not known (hh-ticket, older rows) —
    the issue then links the thread root as before."""
    case = store.case(row["channel"], row["thread_ts"])
    return case["trigger_ts"] if case else None


def _work_decision(store, routes, channel, thread_ts, repo, cls) -> dict | None:
    """The enqueue decision for a created ticket (PR-1b): the work item row to
    insert, or None when no item belongs to this ticket.

    The repo must be in the ONE `[work] repos` list (dark default), and the
    thread's trigger provenance is RE-checked (plan step 3: gates at enqueue
    AND at run): the row must exist, be well-formed and carry no connector
    marker — otherwise the item is `refused` with the reason word, never
    silently dropped. The complaint class does NOT gate this (R4-3).
    """
    if lead_owns(store, routes, channel, thread_ts):
        return None
    if repo not in work_repos(routes):
        return None  # dark default: an empty/absent [work] repos enqueues nothing
    case = store.case(channel, thread_ts)
    if case is not None and not case["worker"] and case_settings(routes)["enabled"]:
        return {"repo": repo, "cls": cls, "state": "refused", "reason": "backlog"}
    trigger_ts = store.work_trigger(channel, thread_ts)
    provenance = store.admission_provenance(channel, trigger_ts)
    if (provenance is None
            or provenance["has_bot_id"] or provenance["has_app_id"] or provenance["has_bot_profile"]):
        return {"repo": repo, "cls": cls, "state": "refused", "reason": "provenance"}
    return {"repo": repo, "cls": cls, "state": "queued", "reason": None}


def _maybe_enqueue_work(store, routes, audit, row) -> bool:
    """Idempotently create the ticket's work item when it has none (the sweep
    body, R2 fix 5). Returns True when a row was created (queued or refused)."""
    channel, thread_ts, repo, cls = row["channel"], row["thread_ts"], row["repo"], row["cls"]
    if store.work_item(channel, thread_ts) is not None:
        return False  # one item per ticket: a repeated `created` event adds nothing
    ticket = store.ticket_row(channel, thread_ts)
    issue = ticket["issue"] if ticket else row.get("issue")
    if not isinstance(issue, int):
        return False  # no decided issue number: nothing to work on yet
    decision = _work_decision(store, routes, channel, thread_ts, repo, cls)
    if decision is None:
        return False
    outcome = store.enqueue_work_item(channel, thread_ts, repo, issue, cls,
                                      state=decision["state"], reason=decision["reason"],
                                      now=time.time())
    if audit is not None and outcome == decision["state"]:
        audit.record("work-enqueued" if decision["state"] == "queued" else "work-refused",
                     repo=repo, issue=issue, cls=cls, item=f"{channel}/{thread_ts}",
                     **({"reason": decision["reason"]} if decision["reason"] else {}))
    return True


def sweep_work_orphans(store, routes, audit=None) -> int:
    """Adopt created tickets that have no work item (R2 fix 5, the safety net).

    The primary path enqueues inside the ticket_created transaction; this
    sweep (run at dispatcher start and on every tick) catches whatever fell
    through anyway — a round-1 row, a hand-restored db, a future refactor.
    Each orphan is adopted exactly once (UNIQUE + INSERT OR IGNORE).
    """
    adopted = 0
    for row in store.created_tickets_without_work_items():
        try:
            if _maybe_enqueue_work(store, routes, audit, row):
                adopted += 1
        except Exception as exc:  # noqa: BLE001 - one orphan must not kill the sweep
            log_exc(logger, "work orphan sweep", exc)
    return adopted


def _adopt_ticket(store, gh, row, routes, audit, poster) -> dict:
    channel, thread_ts, repo = row["channel"], row["thread_ts"], row["repo"]
    asked = time.time()  # what GitHub shows is as old as the question, not as its answer
    numbers = _own_issues(gh, row)
    if numbers:  # the issue of another thread is never taken over
        numbers = {n for n in numbers if not store.issue_of_another_thread(repo, n, channel, thread_ts)}
    if numbers and len(numbers) >= 2:
        return _fail_ticket(store, row, "ambiguous-marker", routes, audit, poster)
    if numbers:
        (number,) = numbers
        # R2 fix 5: the adoption path reaches `created` too — the same
        # same-transaction enqueue applies here.
        work = _work_decision(store, routes, channel, thread_ts, row["repo"], row["cls"])
        if not store.ticket_created(channel, thread_ts, number, now=time.time(), work=work):
            return {"ok": False, "error": "exists"}
        if audit is not None:
            audit.record("ticket-adopted", repo=repo, issue=number, channel=channel, thread_ts=thread_ts)
        return {"ok": True, "note": f"найдена существующая issue #{number}, привязана к треду"}
    if numbers is None and audit is not None:
        audit.record("ticket-list-failed", repo=repo, channel=channel, thread_ts=thread_ts)
    if not case_settings(routes)["enabled"]:  # nobody would see it wait: give up and say so
        if row["adoption_misses"] + 1 >= TICKET_ADOPTION_MAX_ATTEMPTS:
            return _fail_ticket(store, row, "uncertain-not-found", routes, audit, poster)
        store.ticket_adoption_missed(channel, thread_ts, now=time.time())
        return {"ok": False, "error": "gh"}
    if numbers is None:  # a failed read proves nothing about the issue: not a miss
        store.ticket_uncertain(channel, thread_ts, now=time.time())
        return {"ok": False, "error": "gh"}
    if 0 <= asked - row["updated_at"] < TICKET_SEARCH_SPACING_S:
        return {"ok": False, "error": "gh"}
    store.ticket_adoption_missed(channel, thread_ts, now=time.time())
    misses = row["adoption_misses"] + 1
    if (misses % TICKET_ADOPTION_MAX_ATTEMPTS or misses > TICKET_FAST_RECREATE_MISSES
            and misses % TICKET_SLOW_RECREATE_MISSES):
        return {"ok": False, "error": "gh"}
    # Several clean reads in a row found no marker: the create never happened.
    if audit is not None:
        audit.record("ticket-recreate", repo=repo, channel=channel, thread_ts=thread_ts, misses=misses)
    # A missing label fails every create in that repo; an existing one makes this a no-op error.
    gh.run(["label", "create", TICKET_LABEL, "-R", repo])
    return _create_ticket(store, gh, row, audit, routes, again=True)


def handle_ticket(store, gh, routes: dict, turn_id: str, request: dict, audit=None, *, poster=None) -> dict:
    """One hh-ticket request: turn the turn's own thread into one GitHub issue.

    Every destination fact comes from trusted state: the slot resolves
    through the same `resolve` as hh-say, the repository must be in the
    `[work] repos` allowlist (fail closed), and the immutable admission
    provenance of the thread's trigger must exist and carry no connector
    marker — otherwise no issue (plan A3/A6). The issue itself is built by
    CODE from that record only; one ticket per (channel, thread_ts), the
    durable claim precedes the gh call, and the marker lookup can
    recover an issue without repeating a possible write.
    """
    argv = request.get("ticket_argv")
    if (not isinstance(argv, list) or not argv
            or not all(isinstance(word, str) and word and "\n" not in word for word in argv)):
        return {"ok": False, "error": "bad-op"}
    spec = ticket_registry.validate(argv)
    if spec is None:
        return {"ok": False, "error": "bad-op"}
    info = store.turn_info(turn_id)
    if not info or info["closed"] or info["authority"] not in ("task", "report"):
        return {"ok": False, "error": "no-turn"}
    destination = resolve(store, turn_id, spec["slot"], False)
    if destination is None:
        return {"ok": False, "error": "thread"}
    channel, thread_ts, _author = destination
    repo = spec["repo"]
    if repo not in work_repos(routes):
        if audit is not None:
            audit.record("ticket-refused", reason="repo", turn_id=turn_id)
        return {"ok": False, "error": "repo"}
    trigger_ts = store.thread_trigger(channel, thread_ts) or thread_ts
    provenance = store.admission_provenance(channel, trigger_ts)
    if (provenance is None
            or provenance["has_bot_id"] or provenance["has_app_id"] or provenance["has_bot_profile"]):
        if audit is not None:
            audit.record("ticket-refused", reason="provenance", turn_id=turn_id)
        return {"ok": False, "error": "provenance"}
    if gh is None:
        return {"ok": False, "error": "gh"}
    # Requests and reconciliation share this lock for ticket transitions.
    with ticket_thread_lock(channel, thread_ts):
        state = store.claim_ticket(channel, thread_ts, repo, provenance["cls"], now=time.time())
        if state == "created":
            return {"ok": False, "error": "exists"}
        if state == "failed":
            return {"ok": False, "error": "failed"}
        # The stored repo and class are fixed at claim.
        row = store.ticket_row(channel, thread_ts)
        if row is None or row["repo"] != repo:
            if audit is not None:
                audit.record("ticket-refused", reason="repo-mismatch", turn_id=turn_id)
            return {"ok": False, "error": "repo"}
        return _settle_ticket(store, gh, row, routes, audit, poster)


def case_settings(routes: dict | None) -> dict:
    """`[cases]`; the site repo counts only when `[work] repos` allows it."""
    section = (routes or {}).get("cases")
    section = section if isinstance(section, dict) else {}
    repo, authors = section.get("site_repo"), section.get("reply_authors")
    return {
        "enabled": section.get("enabled") is True,
        "site_repo": repo if isinstance(repo, str) and repo in work_repos(routes or {}) else "",
        "authors": frozenset(a for a in authors if isinstance(a, str) and a)
        if isinstance(authors, list) else frozenset(),
    }


def staff_reply_prefix(channel: str, user: str, routes: dict, bot_user: str) -> str:
    """Only for an author already verified by admission or the lead, never a user from reply text."""
    if (not roles.is_intake_toplevel(channel, routes) or not isinstance(user, str)
            or not roles.USER_ID_RE.fullmatch(user) or user in roles.self_ids(routes)
            or user in (bot_user, _owner_id_for_staff_posts(routes), roles.DEFAULT_OWNER_ID)):
        return ""
    return f"<@{user}> "


def case_reply_text(text: str, channel: str, routes: dict | None) -> str | None:
    """None: too long for one post, as written or as masked. A cut answer must not count as said."""
    # Below REPLY_LIMIT: a Slack section holds 3000 characters, the guard may add a few.
    masked = _mask_post_text(text)
    return _guard_staff_post_text(masked, channel, routes) \
        if max(len(text), len(masked)) <= CASE_REPLY_LIMIT else None


def open_site_case(store, gh, routes, audit, poster, channel, thread_ts, trigger_ts, *, worker=True,
                   carry=True) -> str:
    outcome = _open_site_case(store, gh, routes, audit, poster, channel, thread_ts, trigger_ts, worker)
    # An unfiled issue is raised by link; the complaint text goes to the digest only when no case has it.
    if carry:
        try:
            store.watch_carry(channel, trigger_ts, outcome != "off", now=time.time())
        except Exception as exc:  # noqa: BLE001 - the row is the digest's either way (#1178 п.2):
            # on "off" another complaint's claim already released it in the same transaction
            # that took the case, and "pending" here would promise a task that will not exist.
            log_exc(logger, "site case carry", exc)
    return outcome


def _open_site_case(store, gh, routes, audit, poster, channel, thread_ts, trigger_ts, worker) -> str:
    """The first site handoff of a thread becomes an issue. "created" only when it exists; "pending" when
    the retry timer goes on with it; "off" when no issue belongs to it and the coordinator digest carries it."""
    settings = case_settings(routes)
    repo = settings["site_repo"]
    provenance = store.admission_provenance(channel, trigger_ts)
    if (not settings["enabled"] or not repo or gh is None or provenance is None
            or provenance["has_bot_id"] or provenance["has_app_id"] or provenance["has_bot_profile"]):
        return "off"
    with ticket_thread_lock(channel, thread_ts):
        ticket = store.ticket_row(channel, thread_ts)
        if ticket is None:
            store.claim_ticket(channel, thread_ts, repo, provenance["cls"], now=time.time(), worker=worker,
                               ack_due=worker, trigger_ts=trigger_ts)
            ticket = store.ticket_row(channel, thread_ts)
        case = store.case(channel, thread_ts)
        if case and case["trigger_ts"] not in (None, trigger_ts):
            return "off"  # the issue was filed for another complaint of the thread: this one is a row of its own
        if ticket["state"] == "failed" or ticket["repo"] not in work_repos(routes):
            return "off"  # several issues carry the marker, or a closed-off repo: a person decides
        if ticket["state"] == "claimed":  # anything later needs a lookup first: the retry timer does it
            _settle_ticket(store, gh, ticket, routes, audit, poster)
            ticket = store.ticket_row(channel, thread_ts)
        return "created" if ticket["state"] == "created" else "pending"


def reconcile_tickets(store, gh, routes: dict, audit=None, *, poster=None) -> None:
    """Resolve unfinished tickets at startup and on the retry timer."""
    if case_settings(routes)["enabled"]:
        if not store.watch_meta_value(CASES_ENABLED_MARK):  # at start, before the first complaint is served
            store.forget_adoption_misses()  # without cases a failed read counted as one
            store.set_watch_meta(CASES_ENABLED_MARK, time.time())
        store.revive_uncertain_tickets()
    else:
        if store.watch_meta_value(CASES_ENABLED_MARK):
            store.forget_adoption_misses()  # with cases they were not a countdown to giving up
            store.set_watch_meta(CASES_ENABLED_MARK, 0.0)
        store.release_carried_rows()
    retry_ticket_notices(store, poster, routes, audit)
    repos = work_repos(routes)
    deadline = time.monotonic() + RECONCILE_BUDGET_S
    for pending in store.tickets_in_progress():
        if time.monotonic() > deadline:
            break  # a hanging GitHub must not hold the listener; the rest goes first next time
        channel, thread_ts = pending["channel"], pending["thread_ts"]
        try:
            with ticket_thread_lock(channel, thread_ts):
                row = store.ticket_row(channel, thread_ts)
                if row is None or row["state"] in ("created", "failed"):
                    continue
                if row["repo"] not in repos:
                    if audit is not None:
                        audit.record("ticket-reconcile-skipped", reason="repo", repo=row["repo"])
                    continue
                _settle_ticket(store, gh, row, routes, audit, poster)
        except Exception as exc:  # noqa: BLE001 - one ticket must not kill the startup pass
            log_exc(logger, "ticket reconcile", exc)


def handle_request(store, poster, owner_id: str, style_fn, request: dict, audit=None, bot_user: str = "", ops=None, gh=None, routes: dict | None = None, inbox=None) -> dict:
    """One hh-say, hh-read, hh-ops or hh-ticket request. Refusals say ok:false.

    `inbox` is the coordinator sink (tools/hh/inbox.py); when None, a
    file-only fallback Inbox over the documented state dir is used, so a
    wrap-up summary is never lost even unwired."""
    turn_id = request.get("turn_id")
    if not isinstance(turn_id, str):
        return {"ok": False}
    if turn_id in (WATCH_DIGEST_KIND, OWNER_QUESTION_KIND) or \
            request.get("kind") in (WATCH_DIGEST_KIND, OWNER_QUESTION_KIND):
        # The digest is delivered in-process only (post_watch_digest).
        if audit is not None:
            audit.record("say-refused", reason=WATCH_DIGEST_REFUSED, turn_id=turn_id[:64])
        return {"ok": False}
    if "read_day" in request:
        return handle_read(store, poster, turn_id, request, bot_user, audit)
    if "ops_argv" in request:
        result = handle_ops(store, ops, turn_id, request, audit, poster, style_fn, routes=routes or {})
        reason = result.get("error")
        if (poster is not None and reason not in (None, "no-turn", "bad-op", "invalid-phone", "ambiguous")
                and _notify_ops_failure(store, poster, turn_id, request["ops_argv"], reason, audit,
                                        routes=routes or {}, inbox=inbox)):
            result["staff_notified"] = True
        return result
    if "ticket_argv" in request:
        # One ticket per thread: the turn post lock keeps a double-fire of
        # THIS turn out, and the per-thread ticket lock inside handle_ticket
        # serializes every create path (request and reconcile alike, R2-1).
        with store.turn_post_lock(turn_id):
            return handle_ticket(store, gh, routes or {}, turn_id, request, audit, poster=poster)
    with store.turn_post_lock(turn_id):
        # r16 #832: count before any refusal — empty stdin and resolve
        # refusals still mark a failed delivery at turn settle.
        store.count_turn_attempt(turn_id)
        text = request.get("text")
        if not isinstance(text, str) or not text.strip():
            return {"ok": False}
        return _post_locked(store, poster, owner_id, style_fn, request, turn_id, text, audit, routes or {},
                            inbox=inbox, gh=gh)


def _site_handoff_failed(store, turn_id, key, reason, *, delivered=None):
    if delivered is not None:
        try:
            store.recover_site_owner_handoff(key, delivered=delivered)
        except Exception as exc:  # noqa: BLE001 - still try to alert if claim recovery failed
            log_exc(logger, "site handoff recovery", exc)
    channel, thread_ts, _ = key
    try:
        store.queue_ops_owner_alert(turn_id, [channel, thread_ts, "site-handoff", reason],
                                    OPS_ALERT_ATTEMPTS, handoff=True)
    except Exception as exc:  # noqa: BLE001 - do not change the Slack delivery result
        log_exc(logger, "site handoff alert", exc)


def queue_site_handoff(store, poster, key, *, watch_item, audit, routes, gh, lead=False, later=False,
                       claim=False):
    """The durable digest row and existing site-case path, before any staff message.
    With `claim` the handoff is taken together with its row; None when it was taken before."""
    channel, thread_ts, trigger_ts = key
    settings = case_settings(routes)
    with ticket_thread_lock(channel, thread_ts):
        ticket = store.ticket_row(channel, thread_ts)
        available = settings["enabled"] and bool(settings["site_repo"]) and gh is not None
        if ticket is not None:
            store.sync_cases(now=time.time())
            if lead:
                # The lead supplies its own one acknowledgement, even for an adopted case.
                store.case_set(channel, thread_ts, worker=0, ack_due=0)
                case = store.case(channel, thread_ts)
                if (available and case["state"] == "closed" and case["issue"] is not None
                        and case["repo"] in work_repos(routes)):
                    # Staff added a request after the answer: the same issue goes on, as when a person reopens it.
                    if not _gh_ok(gh.run(["issue", "reopen", str(case["issue"]), "-R", case["repo"]])):
                        raise RuntimeError("issue not reopened")
                    store.case_set(channel, thread_ts, state="open", closed_at=None, raised_why=None,
                                   seen_at=time.time())
        queued = store.watch_enqueue_item(
            watch_item, now=time.time(), carried=available and ticket is None and not lead,
            later_in=thread_ts if ticket is not None and (not lead or later) else None, claim=key if claim else None)
        if claim and queued is None:
            return None
    if not available or (not lead and ticket is not None):
        return "off"
    try:
        # Keep lead context in the coordinator's digest, not in the issue's fixed, PII-free body.
        if lead:
            return open_site_case(store, gh, routes, audit, poster, channel, thread_ts, trigger_ts,
                                  worker=False, carry=False)
        return open_site_case(store, gh, routes, audit, poster, channel, thread_ts, trigger_ts)
    except Exception as exc:
        if lead and store.ticket_row(channel, thread_ts) is None:
            raise  # The lead still owns it; a restart must retry case creation.
        log_exc(logger, "site case", exc)
        return "pending"


def site_handoff_ack(outcome):
    return _mask_post_text({"created": SITE_DIGEST_ACK, "pending": SITE_PENDING_ACK}.get(
        outcome, SITE_QUEUED_ACK))


def _post_site_handoff(store, poster, turn_id, key, style, *, include_status, watch_item, audit, routes, gh=None):
    channel, thread_ts, _ = key
    try:
        outcome = queue_site_handoff(store, poster, key, watch_item=watch_item, audit=audit, routes=routes, gh=gh,
                                     claim=True)
    except Exception as exc:  # noqa: BLE001 - no thread post without a durable queue row
        log_exc(logger, "site handoff enqueue", exc)
        if audit is not None:
            audit.record("site-handoff-failed", reason="enqueue", channel=channel, ts=watch_item["ts"])
        return {"ok": False}
    if outcome is None:
        if not store.site_owner_handoff_delivered(key):
            return {"ok": False}
        store.count_turn_post(turn_id)
        return {"ok": True}
    thread_text = site_handoff_ack(outcome)
    if outcome == "created":
        style = {**(style or {}), "block_id": CASE_ACK_BLOCK}
    try:
        _staff_post(poster, routes, channel, thread_text, thread_ts=thread_ts, style=style)
    except Exception as exc:  # noqa: BLE001 - an unknown outcome is not safe to retry
        log_exc(logger, "site handoff send", exc)
        if isinstance(exc, SlackPostRejected) and outcome != "off":
            # The handoff stays (it names the thread of this row), the case loop says the ack.
            _site_handoff_failed(store, turn_id, key, "send-rejected")
        elif isinstance(exc, SlackPostRejected):
            _site_handoff_failed(store, turn_id, key, "send-rejected", delivered=False)
        else:
            if outcome == "created":  # it may have arrived: not repeated
                store.case_set(channel, thread_ts, ack_due=0)
            _site_handoff_failed(store, turn_id, key, "send-unknown")
        if audit is not None:
            audit.record("site-handoff-failed", reason="send-rejected" if isinstance(exc, SlackPostRejected)
                         else "send-unknown", channel=channel, ts=watch_item["ts"])
        return {"ok": False}
    try:
        if outcome == "created":
            store.case_set(channel, thread_ts, ack_due=0)
        store.record_site_owner_handoff(key)
    except Exception as exc:  # noqa: BLE001 - Slack confirmed delivery despite the local failure
        log_exc(logger, "site handoff record", exc)
        _site_handoff_failed(store, turn_id, key, "posted-record-failed", delivered=True)
    try:
        if include_status:
            store.record_ops_notice(turn_id, staff=True)
        else:
            store.count_turn_post(turn_id)
    except Exception as exc:  # noqa: BLE001 - the thread reply is already delivered
        log_exc(logger, "site handoff count", exc)
    if audit is not None:
        audit.record("site-handoff-queued", channel=channel, ts=watch_item["ts"], route=watch_item["route"],
                     urgency=watch_item["urgency"])
    return {"ok": True}


def _wrapup_key(masked: str) -> str:
    """The day is a part of the key: the same words on another day are another summary."""
    return inbox_mod.content_key("wrapup", time.strftime("%Y-%m-%d"), masked[:2000])


def _deliver_wrapup_inbox(text: str) -> bool:
    """The wrap-up summary to the coordinator inbox (owner decision 17.12.2026):
    the `__owner__` authority gate stays wrapup-only, only the delivery moved.
    A content-hash key dedupes a catch-up rerun after a lost delivery."""
    box = inbox_mod.Inbox(gh=None)
    try:
        return bool(box.submit(_wrapup_key(text), "H_H: итог дня", [text]))
    except Exception as exc:  # noqa: BLE001 - never crash the wrap-up delivery
        log_exc(logger, "wrapup inbox submit", exc)
        return False


# 18.12.2026 incident: a plain staff post promising a handover («Передаю
# разработчикам…») went out while nothing was handed over. A real handover
# goes through the explicit --handoff flag or hh-ticket, so a
# plain post carrying both a handover verb and a handover target is refused
# (say-refused: handover-without-handoff) and hh-say exits non-zero with the
# reason — the model sees the refusal and retries with the flag. Deliberately
# blunt and fail-closed for the listed forms: verb and target may sit anywhere
# in the post and negation is not honoured («не передам» is refused too).
# This is not a parser: some negated forms («не передавал») do not match at
# all — the prompts never lead the model to handover words, and on a refusal
# it rephrases. The fixed texts the listener itself posts (SITE_DIGEST_ACK,
# route/hh_ops texts) never pass through this check.
_HANDOVER_VERB_RE = re.compile(
    r"\b(?:переда(?:ю|м|ем|л\w*|дим|но|ется)|(?:отправ|направ)(?:ляю|ил\w*))\b")
_HANDOVER_TARGET_RE = re.compile(
    r"разработчик\w*|в работу|координатор\w*|на проверку|на исправление")
# Fixed promises that refuse on their own, without a handover verb.
_HANDOVER_PHRASE_RE = re.compile(r"ушл\w* в работу|задач\w* заведен\w*")


def _promises_handover(text: str) -> bool:
    lowered = normalize_text(text)  # NFKC, lower, ё→е, whitespace collapsed
    if _HANDOVER_PHRASE_RE.search(lowered):
        return True
    return bool(_HANDOVER_VERB_RE.search(lowered) and _HANDOVER_TARGET_RE.search(lowered))


def _staff_handoff(store, poster, inbox, routes, turn_id, dest, trigger_ts, case, style, audit):
    """--handoff outside #им-развитие: one durable coordinator record, then one fixed ack in the thread.

    The claim is per case (the turn and the case text) and is taken before the ack, so a repeat posts
    nothing more, while another case in the same turn or thread gets its own record and ack."""
    channel, thread_ts = dest
    case_id = f"{turn_id}:{hashlib.sha256(case.strip().encode()).hexdigest()[:12]}"
    key = (channel, thread_ts, case_id)

    def refused(reason, kind="staff-handoff-failed"):
        if audit is not None:
            audit.record(kind, reason=reason, channel=channel, thread_ts=thread_ts)
        return {"ok": False, "reason": reason}

    if not store.claim_site_owner_handoff(key):
        if store.site_owner_handoff_delivered(key):
            return {"ok": True}
        return refused("handoff-in-flight", "site-handoff-refused")
    permalink = message_link(channel, trigger_ts or thread_ts)
    body = [clip(mask_case_text(case), SUMMARY_LIMIT)] + ([f"<{permalink}|сообщение>"] if permalink else [])
    recorded = False
    try:
        recorded = inbox is not None and bool(
            inbox.submit(f"handoff:{channel}:{thread_ts}:{case_id}", "H_H: передача из Slack", body))
    except Exception as exc:  # noqa: BLE001 - no record means no ack
        log_exc(logger, "staff handoff inbox", exc)
    if not recorded:
        store.recover_site_owner_handoff(key, delivered=False)
        return refused("handoff-unavailable")
    try:
        _staff_post(poster, routes, channel, _mask_post_text(SITE_QUEUED_ACK), thread_ts=thread_ts, style=style)
    except SlackPostRejected as exc:  # surely not posted: a retry may ack, the inbox key keeps one record
        log_exc(logger, "staff handoff ack", exc)
        store.recover_site_owner_handoff(key, delivered=False)
        return refused("ack-rejected")
    except Exception as exc:  # noqa: BLE001 - maybe posted: keep the claim, never ack twice
        log_exc(logger, "staff handoff ack", exc)
        return refused("ack-unknown")
    try:
        store.record_site_owner_handoff(key)
        store.count_turn_post(turn_id)
    except Exception as exc:  # noqa: BLE001 - the ack is already delivered
        log_exc(logger, "staff handoff record", exc)
    if audit is not None:
        audit.record("staff-handoff-recorded", channel=channel, thread_ts=thread_ts)
    return {"ok": True}


def _post_locked(store, poster, owner_id, style_fn, request, turn_id, text, audit, routes, inbox=None, gh=None):
    mention_author = request.get("mention_author", False)
    if not isinstance(mention_author, bool):
        return {"ok": False}
    destination = resolve(store, turn_id, request.get("slot"), bool(request.get("owner_dm")), mention_author)
    if destination is None:
        if request.get("owner_dm") and audit is not None:
            audit.record("say-refused", reason=OWNER_DM_REFUSED, turn_id=turn_id)
        return {"ok": False}
    channel, thread_ts, author = destination
    own_thread_ts = thread_ts
    requested_thread = request.get("thread")
    if requested_thread is not None:
        # A reply into a complaint thread of the SAME channel: the ts must be
        # the turn's own thread or one a trusted hh-read delivered; any other
        # channel, DMs and unknown ts are refused.
        if not isinstance(requested_thread, str) or not THREAD_TS_RE.fullmatch(requested_thread):
            return {"ok": False}
        if channel.startswith("D"):
            if audit is not None:
                audit.record("say-refused", reason="thread_dm", turn_id=turn_id)
            return {"ok": False}
        if not _thread_delivered(store, turn_id, channel, requested_thread):
            if audit is not None:
                audit.record("say-refused", reason="thread_unknown", turn_id=turn_id)
            return {"ok": False}
        thread_ts = requested_thread
    info = store.turn_info(turn_id)
    summary = request.get("summary", False)
    if not isinstance(summary, bool) or (summary and (info["authority"] != "wrapup" or channel != "__owner__")):
        return {"ok": False}
    if "approval_request" in request:
        if audit is not None:
            audit.record("say-refused", reason="approval_request_disabled", turn_id=turn_id)
        return {"ok": False}
    style = {}
    try:
        info = store.turn_info(turn_id)
        style = style_fn(info["profile"]) if info else {}
    except Exception:  # noqa: BLE001 - presentation must never fail the post
        style = {}
    # 18.12.2026: the handover must never depend on the model reproducing
    # the hh-ops prefix — an explicit request field (hh-say --handoff)
    # triggers the same site-handoff path under the same conditions. The flag
    # is validated before the wrap-up branch: a non-bool value is refused,
    # and --handoff on the wrap-up destination is refused with an audit
    # record, not silently dropped.
    handoff = request.get("handoff", False)
    if not isinstance(handoff, bool):
        return {"ok": False}
    try:
        if channel == "__owner__":
            if handoff:
                # The wrap-up summary goes to the coordinator inbox; a site
                # handoff has no meaning there.
                if audit is not None:
                    audit.record("site-handoff-refused", reason="owner-channel")
                return {"ok": False, "reason": "owner-channel"}
            # Wrap-up authority only (resolve above). The summary goes to the
            # coordinator inbox, never to a DM of the owner.
            delivered = False
            if inbox is not None:
                try:
                    delivered = bool(inbox.submit(_wrapup_key(_mask_post_text(text)), "H_H: итог дня",
                                                  [_mask_post_text(text)]))
                except Exception as exc:  # noqa: BLE001
                    log_exc(logger, "wrapup inbox", exc)
            if not delivered:
                delivered = _deliver_wrapup_inbox(_mask_post_text(text))
            if not delivered:
                return {"ok": False}
            store.count_turn_post(turn_id, summary=summary)
            return {"ok": True}
        prefix = f"{OPS_STAFF_TEXT}\n\n"
        prefixed = text.startswith(prefix) and bool(text[len(prefix):].strip())
        if (channel == SITE_INTAKE_CHANNEL and thread_ts and roles.is_intake_toplevel(channel, routes)
                and (prefixed or handoff)):
            case = text[len(prefix):].strip() if prefixed else text.strip()
            # Site handoff applies only on the turn's own intake thread; a
            # case aimed at another delivered thread is refused.
            if thread_ts != own_thread_ts:
                if audit is not None:
                    audit.record("site-handoff-refused", reason="other-thread")
                return {"ok": False, "reason": "other-thread"}
            trigger_ts = info["trigger_ts"]
            if not trigger_ts or not THREAD_TS_RE.fullmatch(trigger_ts):
                if handoff and audit is not None:
                    audit.record("site-handoff-refused", reason="no-trigger-ts")
                return {"ok": False, "reason": "no-trigger-ts"}
            include_status = not info["ops_notice"]
            summary = clip(mask_case_text(case), SUMMARY_LIMIT)
            watch_item = {"channel": channel, "ts": trigger_ts, "who": author or "",
                          "summary": summary, "permalink": message_link(channel, trigger_ts),
                          "route": "owner", "urgency": "later"}
            return _post_site_handoff(store, poster, turn_id, (channel, thread_ts, trigger_ts),
                                      style, include_status=include_status, watch_item=watch_item, audit=audit,
                                      routes=routes, gh=gh)
        if handoff:
            # Any other staff thread hands over to the coordinator inbox. The
            # rest is refused with a reason instead of a plain post that would
            # silently drop the request (or lie about it).
            if channel.startswith(("D", "G")):  # direct and group messages
                reason = "dm-channel"
            elif not thread_ts:
                reason = "no-thread"
            elif channel == SITE_INTAKE_CHANNEL:
                reason = "not-intake-channel"
            elif thread_ts != own_thread_ts:
                reason = "other-thread"
            else:
                return _staff_handoff(store, poster, inbox, routes, turn_id, (channel, thread_ts),
                                      info["trigger_ts"], text, style, audit)
            if audit is not None:
                audit.record("site-handoff-refused", reason=reason)
            return {"ok": False, "reason": reason}
        if _promises_handover(text):
            if audit is not None:
                audit.record("say-refused", reason="handover-without-handoff", turn_id=turn_id)
            return {"ok": False, "reason": "handover-without-handoff"}
        if mention_author:
            # Prepend before clipping: the tail is cut, the head mention never is.
            text = f"<@{author}> {text}"
        text = _mask_post_text(text)
        for part in reply.split_reply(clip(text, MAX_SAY_CHARS)):
            # Cutting a long digit token can itself create a card-shaped number.
            part = _mask_post_text(part)
            _staff_post(poster, routes, channel, part, thread_ts=thread_ts, style=style)
        store.count_turn_post(turn_id, summary=summary)
        if not summary:
            try:
                # Round 6 P1-c (#832): remember the text Slack actually got —
                # the answer cache must hold the delivered post, never the
                # model's final narration. A second delivered post makes the
                # turn's answer ambiguous (say_text_count passes 1).
                store.record_say_text(
                    turn_id,
                    _guard_staff_post_text(clip(text, MAX_SAY_CHARS), channel, routes),
                )
            except Exception as exc:  # noqa: BLE001 - the post is already delivered
                log_exc(logger, "hh-say text record", exc)
    except Exception as exc:  # noqa: BLE001 - Slack may raise anything; the text may carry secrets
        log_exc(logger, "hh-say post", exc)
        return {"ok": False}
    return {"ok": True}


def make_listener(sock_path: Path) -> socket.socket:
    """Create, bind and listen; call this before any client can connect."""
    if sock_path.exists():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            try:
                probe.connect(str(sock_path))
            except OSError as exc:
                if exc.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                    raise
                sock_path.unlink(missing_ok=True)
            else:
                raise OSError(errno.EADDRINUSE, "hh-say listener already active")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(sock_path))
        sock_path.chmod(0o600)
        server.listen(16)
    except BaseException:
        server.close()
        raise
    return server


class LiveHandlers:
    """The accepted connections still being served (round 5, finding 2).

    Round 7: every handler thread registers ITSELF as the first statement
    of its run function and deregisters itself in finally, so a handler can
    never finish before it is registered and nothing is retained after it
    exits. stop() closes the registration, shuts every still-open connection
    down - which wakes a handler blocked in recv() - and bounded-joins the
    registered threads. A thread started but not yet registered sees
    stopping at its first statement and exits without reading anything.

    Round 8: that alone still let main() return with a LIVE handler - one
    delayed at its first statement until the stop had begun never reached
    register(), so stop() had no joiner for it. The accept thread is now the
    ONLY creator of handler threads and appends each new Thread to `started`
    under the lock BEFORE calling start(); the handler removes itself in
    finally. stop() joins the accept thread first (bounded), after which no
    new handler can be created and every Thread in `started` has had start()
    called, and only then snapshots `started`, shuts those connections down
    and bounded-joins each one.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[socket.socket, threading.Thread] = {}
        self._started: dict[threading.Thread, socket.socket] = {}
        self._stopping = False
        self._dead = threading.Event()

    def register(self, conn: socket.socket) -> bool:
        """The CALLING thread registers itself; False once stopping.

        This is the handler's first statement: registration cannot come
        after the handler's own finally, so done() always has an entry to
        remove and no finished handler is retained (round 7, finding 1).
        """
        with self._lock:
            if self._stopping:
                return False
            self._live[conn] = threading.current_thread()
            return True

    def track(self, conn: socket.socket, thread: threading.Thread) -> bool:
        """The ACCEPT thread records a handler BEFORE calling start().

        Round 8: because every handler lands here before it can run, stop()
        can bounded-join a handler that has not registered (yet or at all)
        - one delayed at its first statement included. False once stopping:
        the caller must not start the thread at all.
        """
        with self._lock:
            if self._stopping:
                return False
            self._started[thread] = conn
            return True

    def done(self, conn: socket.socket) -> None:
        with self._lock:
            self._live.pop(conn, None)
            self._started.pop(threading.current_thread(), None)

    def abandon(self, thread: threading.Thread) -> None:
        """Round 9: drop a handler whose Thread.start() failed.

        The accept loop tracks the handler BEFORE start(); when the start
        fails the thread never runs, so its finally never fires - the
        accept loop removes the entry itself, under the same lock, and
        closes the connection.
        """
        with self._lock:
            self._started.pop(thread, None)

    def mark_dead(self) -> None:
        """Round 9: the accept loop ended unexpectedly; hh-say is gone.

        The listener polls dead() and stops writing heartbeats, exits
        non-zero, and lets Restart=always / OnFailure and the watchdog see
        a dead endpoint instead of a silent half-alive process.
        """
        self._dead.set()

    def dead(self) -> bool:
        """True once the accept loop has died unexpectedly."""
        return self._dead.is_set()

    def stopping(self) -> bool:
        """True once begin_stop() has been called (a REQUESTED stop).

        Round 10: the accept loop's finally uses this to tell "the loop
        ended because we were asked to stop" from "the loop ended while
        nobody asked" - only the second means hh-say is dead.
        """
        with self._lock:
            return self._stopping

    def __len__(self) -> int:
        with self._lock:
            return len(self._live)

    def begin_stop(self) -> None:
        """Close the registration; the caller then joins the accept thread."""
        with self._lock:
            self._stopping = True

    def join_started(self) -> None:
        """Snapshot `started`, shut their connections down, join each.

        Call this only after the accept thread has exited: then no new
        handler can be created and every Thread in `started` has had
        start() called (round 8).
        """
        with self._lock:
            started = list(self._started.items())
        for _thread, conn in started:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for thread, _conn in started:
            _join_bounded(thread, HANDLER_JOIN_S)

    def stop(self, accept_thread: threading.Thread | None = None) -> None:
        """Close the registration, wake and bounded-join every handler.

        Round 8: with an accept thread given, JOIN IT FIRST (bounded) - the
        caller must already have closed the listening socket so its accept()
        returns - and only then join the handlers, so no handler thread is
        created after the snapshot and none is left alive at return.
        """
        self.begin_stop()
        if accept_thread is not None and accept_thread is not threading.current_thread():
            _join_bounded(accept_thread, ACCEPT_JOIN_S)
        self.join_started()


def serve_forever(server: socket.socket, store, poster, owner_id: str, style_fn, audit=None, bot_user: str = "", ops=None, gh=None, routes: dict | None = None, handlers: LiveHandlers | None = None, inbox=None) -> None:
    """Blocking accept loop; run it in a daemon thread via start()."""
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
    if handlers is None:
        handlers = LiveHandlers()

    def handle_connection(conn):
        # Round 7: register FIRST, in the handler's own thread. If the stop
        # already happened this thread arrived too late to be joined by it,
        # so it closes its connection and exits without reading or
        # dispatching anything (findings 1 and 2: nothing is retained, no
        # request is served after stop()).
        # Round 8: the finally removes THIS thread from `started` (where the
        # accept thread put it before start()) on every exit path, so stop()
        # always finds a joinable, current view of the live handlers.
        try:
            if not handlers.register(conn):
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                conn.close()
                return
            with conn:
                conn.settimeout(CONNECTION_TIMEOUT_S)
                try:
                    credentials = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    _, uid, _ = struct.unpack("3i", credentials)
                    if uid != os.getuid():
                        response = {"ok": False}
                    else:
                        payload = _read_request(conn)
                        response = (handle_request(store, poster, owner_id, style_fn, payload, audit, bot_user, ops, gh, routes,
                                                   inbox)
                                    if payload else {"ok": False})
                except Exception as exc:  # noqa: BLE001
                    log_exc(logger, "hh-say request", exc)
                    response = {"ok": False}
                try:
                    conn.sendall(json.dumps(response).encode() + b"\n")
                except OSError as exc:
                    log_exc(logger, "hh-say response", exc)
        finally:
            handlers.done(conn)
            slots.release()

    # Round 9, review finding 1: an unexpected exception must never end the
    # accept loop SILENTLY - the listener would keep writing heartbeats over
    # a dead hh-say and the watchdog would never notice. Anything that
    # escapes the loop is logged by type only. Only a failed handler
    # Thread.start() is survivable: it closes its one connection, frees its
    # slot and accepting continues after a bounded backoff.
    # Round 10, review finding 1: a plain `break` ended the loop just as
    # silently (repro: OSError(EMFILE) from accept()). Transient accept
    # errors are now retried in place with a bounded backoff and the errno
    # NAME in the log; a persistent one gives up after a bounded number of
    # tries. And the whole loop got a finally: ANY exit while stop was NOT
    # requested - exception, give-up or plain break - marks hh-say dead, so
    # the listener stops beating and exits non-zero (code 6) and nobody is
    # left accepting silently.
    try:
        consecutive_failures = 0
        backoff_s = ACCEPT_RETRY_BACKOFF_S
        while True:
            try:
                conn, _ = server.accept()
            except OSError as exc:
                if handlers.stopping():
                    break  # the requested stop shut the listening socket down
                if exc.errno in TRANSIENT_ACCEPT_ERRNOS and consecutive_failures < ACCEPT_RETRY_LIMIT:
                    consecutive_failures += 1
                    logger.warning(
                        "hh-say accept failed (%s), retrying %d/%d",
                        errno.errorcode.get(exc.errno, "errno %d" % (exc.errno,)),
                        consecutive_failures,
                        ACCEPT_RETRY_LIMIT,
                    )
                    time.sleep(backoff_s)
                    backoff_s = min(backoff_s * 2, ACCEPT_RETRY_BACKOFF_MAX_S)
                    continue
                break  # unknown error or retries exhausted; the finally marks dead
            consecutive_failures = 0
            backoff_s = ACCEPT_RETRY_BACKOFF_S
            if not slots.acquire(blocking=False):
                conn.close()
                continue
            # Round 8: the serve loop is the ONLY creator of handler threads; it
            # tracks each one under the lock BEFORE start(), so stop() can join
            # it even while it is still ahead of its first statement. The
            # handler registers itself (round 7), so it can never finish before
            # registration.
            handler = threading.Thread(target=handle_connection, args=(conn,), daemon=True, name="hh-say-conn")
            if not handlers.track(conn, handler):
                conn.close()
                slots.release()
                continue
            try:
                handler.start()
            except Exception as exc:  # noqa: BLE001 - e.g. RuntimeError: can't start new thread
                # Round 9: the thread never ran, so its finally never fires;
                # the accept loop itself untracks it, closes the accepted
                # connection and frees the slot. Logged once, type only.
                handlers.abandon(handler)
                conn.close()
                slots.release()
                logger.warning(
                    "hh-say handler start failed (%s); connection closed, accepting continues",
                    type(exc).__name__,
                )
                time.sleep(HANDLER_START_RETRY_S)
    except BaseException as exc:  # noqa: BLE001 - logged, never silent
        log_exc(logger, "hh-say accept loop", exc)
    finally:
        # Round 10: the loop ended. Unless a stop was requested, nobody is
        # accepting any more - the same dead flag as round 9.
        if not handlers.stopping():
            handlers.mark_dead()


def _read_request(conn: socket.socket) -> dict | None:
    chunks = []
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            break
        chunks.append(chunk)
        if sum(len(part) for part in chunks) > MAX_REQUEST_BYTES:
            return None
        if b"\n" in chunk:
            break
    try:
        request = json.loads(b"".join(chunks).split(b"\n", 1)[0].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return request if isinstance(request, dict) else None


def start(sock_path: Path, store, poster, owner_id: str, style_fn, audit=None, bot_user: str = "", ops=None, gh=None, routes: dict | None = None, inbox=None) -> threading.Thread:
    """Create the runtime dir, bind the socket, then serve in a daemon thread."""
    sock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    sock_path.parent.chmod(0o700)
    server = make_listener(sock_path)  # bound before the thread runs
    inode = sock_path.stat().st_ino
    handlers = LiveHandlers()
    thread = threading.Thread(
        target=serve_forever, args=(server, store, poster, owner_id, style_fn, audit, bot_user, ops, gh, routes, handlers, inbox),
        daemon=True, name="hh-say",
    )

    def cleanup() -> None:
        # shutdown wakes a blocking accept() (close alone does not), so the
        # serve thread can be joined promptly (round 4, review finding 3).
        # Round 8 order: set stopping, close the listening socket, then JOIN
        # THE ACCEPT THREAD FIRST (bounded). After it has exited no new
        # handler can be created and every Thread in `started` has had
        # start() called; only then does join_started() shut their
        # connections down (waking recv()) and bounded-join each, so no
        # handler - not even one delayed at its first statement - outlives
        # the stop.
        handlers.begin_stop()
        try:
            server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        server.close()
        _join_bounded(thread, ACCEPT_JOIN_S)
        handlers.join_started()
        try:
            if sock_path.stat().st_ino == inode:
                sock_path.unlink()
        except FileNotFoundError:
            pass

    atexit.register(cleanup)
    # Round 3 D (clean exit): the same cleanup atexit runs at process exit,
    # exposed for an in-process stop — a listener whose startup failed must
    # not leave a live hh-say socket behind.
    thread.stop = cleanup  # type: ignore[attr-defined]
    # Round 9: the listener polls this to notice a dead accept thread and
    # stop writing heartbeats over a dead hh-say.
    thread.is_dead = handlers.dead  # type: ignore[attr-defined]
    thread.start()
    return thread
