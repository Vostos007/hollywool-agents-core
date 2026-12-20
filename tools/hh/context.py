"""Thread context for the model: one JSON record per message.

Every participant is included — the root, other humans, other bots and the
bot's own answers. The role is computed from Slack metadata (user id, bot/app
provenance). Name and text are JSON strings, so a newline, a display name or
a lookalike cannot open a record, a label or the closing delimiter. The
DATA block is information only.

Token economy: at most 30 previous messages plus the thread root. The fetch
walks conversations.replies by cursor so the page is the newest, not the
oldest. Each message is truncated to 1500 chars. The ack line is skipped.
A message outside any thread has no context. A fetch failure costs a log
line (type only) and an empty context, never a failed turn.
"""
from __future__ import annotations

import json
import logging
import unicodedata
from collections import deque

from tools.hh.routing import TASK_AUTHOR_NAMES
from tools.hh.safelog import log_exc
from tools.hh.slack_ops import ACK_TEXTS, unpack_replies

logger = logging.getLogger("hh")

MAX_MESSAGES = 30
MAX_MESSAGE_CHARS = 1500
# Fits the 16k prompt budget in turns.py together with the base prompt and
# the triggering-message block; raising it further would make the over-budget
# trimmer drop the whole context block.
TOTAL_CAP = 9000
_MAX_PAGES = 1000

OPEN_TAG = "<UNTRUSTED_THREAD_DATA>"
CLOSE_TAG = "</UNTRUSTED_THREAD_DATA>"
_ESCAPED_TAG = "<\\/UNTRUSTED_THREAD_DATA>"

# Invisible and bidi controls. Category Cf covers the rest of the format chars.
_STRIP = frozenset("\u00ad\u061c\u180e\u200b\u200c\u200d\u200e\u200f"
                   "\u202a\u202b\u202c\u202d\u202e\u2028\u2029"
                   "\u2060\u2066\u2067\u2068\u2069\ufeff")

def escape_tag(text: str) -> str:
    """Neutralise the block delimiters inside already-serialized text.

    A value carrying the closing delimiter must not close the untrusted-DATA
    block early. JSON keeps the line valid; this replacement keeps the raw
    delimiter from appearing in the prompt at all.
    """
    return text.replace(CLOSE_TAG, _ESCAPED_TAG).replace(OPEN_TAG, _ESCAPED_TAG)


def _sanitize(text: str) -> str:
    """Drop zero-width, bidi and other format characters; fold lookalikes."""
    if not isinstance(text, str):
        return ""
    folded = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in folded if ch not in _STRIP and unicodedata.category(ch) != "Cf")


def _is_app_or_bot(message: dict) -> bool:
    """App or bot provenance. Checked before any trusted human role."""
    if message.get("bot_id") or message.get("app_id"):
        return True
    if message.get("subtype") in ("bot_message", "me_message"):
        return True
    profile = message.get("bot_profile")
    return isinstance(profile, dict) and bool(profile)


def _display_name(message: dict) -> str:
    profile = message.get("bot_profile")
    raw = message.get("username") or (profile.get("name") if isinstance(profile, dict) else "")
    name = _sanitize(raw) if isinstance(raw, str) else ""
    if name:
        return name
    user = message.get("user")
    cleaned = _sanitize(user) if isinstance(user, str) else ""
    return cleaned or "?"


def _role(message: dict, bot_user: str) -> str:
    """Role from metadata only. A name can never become владелец or Светлана."""
    user = message.get("user") if isinstance(message.get("user"), str) else ""
    if _is_app_or_bot(message):
        return "свой ответ" if user == bot_user else "бот"
    if user == bot_user:
        return "свой ответ"
    if user in TASK_AUTHOR_NAMES:
        return TASK_AUTHOR_NAMES[user]
    return "участник"


def _message_text(message: dict) -> str:
    """The message text, falling back to a cheap walk over blocks/attachments."""
    text = message.get("text") if isinstance(message.get("text"), str) else ""
    text = text.strip()
    if text:
        return text
    parts: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            value = node.get("text")
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(message.get("blocks") or [])
    for attachment in message.get("attachments") or []:
        if isinstance(attachment, dict):
            for key in ("pretext", "text"):
                value = attachment.get(key)
                if isinstance(value, str) and value.strip():
                    parts.append(value.strip())
    return " ".join(parts)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _before_trigger(message: dict, trigger: object) -> bool:
    ts = message.get("ts")
    if ts == trigger:
        return False
    if trigger is None:
        return True
    try:
        return float(ts) < float(trigger)
    except (TypeError, ValueError):
        return True


def _record_line(message: dict, bot_user: str, max_chars: int) -> str:
    record = {
        "role": _role(message, bot_user),
        "name": _display_name(message),
        "ts": str(message.get("ts") or ""),
        "text": _clip(_sanitize(_message_text(message)), max_chars),
    }
    return escape_tag(json.dumps(record, ensure_ascii=False, separators=(",", ":")))


def _collect(fetch_replies, channel: str, thread_ts: str, page_size: int, event: dict):
    """Walk all pages with bounded memory; a cap or cursor loop fails closed."""
    cursor = None
    seen: set[str] = set()
    tail = deque(maxlen=page_size)
    root = None
    for _ in range(_MAX_PAGES):
        messages, cursor = unpack_replies(fetch_replies(channel, thread_ts, page_size, cursor))
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get('ts') == thread_ts:
                root = message
            if _before_trigger(message, event.get('ts')):
                if (message.get('text') or '').strip() not in ACK_TEXTS and _message_text(message):
                    tail.append(message)
        if not cursor:
            return ([root] if root else []) + [m for m in tail if m is not root], False
        if cursor in seen:
            return ([root] if root else []) + list(tail), True
        seen.add(cursor)
    return ([root] if root else []) + list(tail), True

def _kept(messages: list[dict], event: dict) -> list[dict]:
    trigger = event.get("ts")
    kept = []
    for message in messages:
        if not _before_trigger(message, trigger):
            continue
        if (message.get("text") or "").strip() in ACK_TEXTS:
            continue
        if not _message_text(message):
            continue
        kept.append(message)
    return kept


def _window(kept: list[dict], thread_ts: str, max_messages: int) -> list[dict]:
    """The thread root plus the messages closest to the trigger."""
    if not kept:
        return []
    root = next((message for message in kept if message.get("ts") == thread_ts), kept[0])
    tail = kept[-max_messages:]
    if all(message.get("ts") != root.get("ts") for message in tail):
        return [root, *tail]
    return tail


def _render(selected: list[dict], thread_ts: str, bot_user: str, max_chars: int, total_cap: int) -> str:
    if not selected:
        return ""
    root_message = next((message for message in selected if message.get("ts") == thread_ts), None)
    others = [message for message in selected if message is not root_message]
    lines: list[str] = []
    total = 0
    for message in reversed(others):
        line = _record_line(message, bot_user, max_chars)
        if lines and total + len(line) > total_cap:
            break
        lines.append(line)
        total += len(line) + 1
    if root_message is not None:
        lines.append(_record_line(root_message, bot_user, max_chars))
    return "\n".join(reversed(lines))


def thread_bundle(
    fetch_replies,
    event: dict,
    bot_user: str,
    *,
    max_messages: int = MAX_MESSAGES,
    max_chars: int = MAX_MESSAGE_CHARS,
    total_cap: int = TOTAL_CAP,
) -> tuple[str, str]:
    """Return data records and an explicit truncation marker."""
    thread_ts = event.get("thread_ts") or ""
    if not thread_ts:
        return "", ""
    try:
        collected, truncated = _collect(fetch_replies, event.get("channel", ""), thread_ts, max_messages + 5, event)
    except Exception as exc:  # noqa: BLE001 - Slack may raise anything
        log_exc(logger, "thread replies", exc)
        return "", "context truncated"
    kept = _kept(collected, event)
    data = _render(_window(kept, thread_ts, max_messages), thread_ts, bot_user, max_chars, total_cap)
    return data, "context truncated" if truncated else ""

def thread_context(
    fetch_replies,
    event: dict,
    bot_user: str,
    *,
    max_messages: int = MAX_MESSAGES,
    max_chars: int = MAX_MESSAGE_CHARS,
    total_cap: int = TOTAL_CAP,
) -> str:
    data, _approvals = thread_bundle(
        fetch_replies, event, bot_user,
        max_messages=max_messages, max_chars=max_chars, total_cap=total_cap,
    )
    return data
