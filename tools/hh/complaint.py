"""Listener-only hand-off of the stored Slack thread, with no author IDs.

Drop raw Slack angle tokens whole before decoding. Decode the remaining text
with up to four HTML/percent passes, normalize Unicode, then run the shared
PII masker on the full message. Apply the token allowlist without splitting
mask placeholders. Check the same normalized text for any remaining runs of
seven or more digits with separators.
"""
import html
import re
from collections import deque
from unicodedata import category
from urllib.parse import unquote

from tools.hh import classify, context, pii, roles, sayd
from tools.hh.slack_ops import ACK_TEXTS, SlackError, unpack_replies

MAX_BYTES = 32 * 1024
PAGE_SIZE = 100
MAX_PAGES = 20
TRUNCATED = "…\n".encode()
_PUNCTUATION = frozenset(".,;:!?()-«»\"'№")
_ANGLE = re.compile(r"<[^<>]*>")
_PIECES = re.compile(r"\S+|\s+")
_DOMAIN_WORD = re.compile(r"[\w.-]+")
# Keep Unicode domains and the existing single-letter www shorthand masked.
_DOMAIN = re.compile(
    # The TLD is letters only, or an IDN TLD in punycode (`.xn--p1ai` is `.рф`).
    r"[^\W_](?:[^\W_]|-)*(?:\.(?:[^\W_]|-)+)*\.(?:[^\W\d_]{2,}|xn--(?:[^\W_]|-)+)|www\.[^\W\d_]",
    re.IGNORECASE,
)
_ENCODED_MARKUP = re.compile(r"%(?:3[ce]|7c)", re.IGNORECASE)
_LINK = "[ссылка]"
_HIDDEN = "[сообщение скрыто]"
_MASK = rf"(?:{re.escape(pii.NUMBER_MASK)}|\[почта скрыта\]|…\d{{2}}-\d{{2}})"
# Keep key=value readable only when the value is already masked.
_PLACEHOLDER = re.compile(rf"=?{_MASK}|{re.escape(_LINK)}")
_TOKEN = re.compile(rf"(?:{_PLACEHOLDER.pattern}|\S)+")
_NUMERIC_TOKEN = re.compile(r"\+?\d[\d ()+.\-]*")
_RESIDUE = re.compile(r"\d(?:[ \t\r\n()+.\-]*\d){6,}")


def _numeric_separator(char: str) -> str:
    kind = category(char)
    if kind == "Pd" or char == "\u2212":
        return "-"
    return " " if kind == "Zs" else char


def _normalize(text: str) -> str:
    # Keep the order-number sign; NFKC would turn it into the letters No.
    folded = "№".join(map(context._sanitize, text.split("№")))
    return "".join(map(_numeric_separator, folded))


def _decode_piece(match: re.Match[str]) -> str:
    text = match[0]
    if text.isspace():
        return _normalize(text)
    for _ in range(4):
        unescaped = html.unescape(text)
        # Encoded URL data must not introduce a new token boundary.
        decoded = _normalize(unquote(_ENCODED_MARKUP.sub("\ufffd", unescaped)))
        decoded = re.sub(r"\s", "\0", decoded)
        if decoded == text:
            break
        text = decoded
    # Decoded spaces can reach the masker once the token is only numeric.
    numeric = text.replace("\0", " ")
    return numeric if _NUMERIC_TOKEN.fullmatch(numeric) else text


def _allow_token(match: re.Match[str]) -> str:
    token = match[0]
    if token.lower().startswith(("mailto:", "tel:")):
        return _LINK
    plain = _PLACEHOLDER.sub(" ", token)
    allowed = _NUMERIC_TOKEN.fullmatch(token) or all(
        char.isalnum() or char in _PUNCTUATION or char == " " for char in plain
    )
    if not allowed or any(_DOMAIN.fullmatch(word.strip(".-")) for word in _DOMAIN_WORD.findall(plain)):
        return _LINK
    return token


def _message_kind(message, bot_user: str, trigger_ts: str) -> str | None:
    if bot_user and message.get("user") == bot_user:
        return "bot" if message.get("ts") != trigger_ts else None
    if (not roles.is_content_message(message) or not message.get("user")
            or any(key in message for key in ("bot_id", "app_id", "bot_profile"))):
        return None
    return "trigger" if message.get("ts") == trigger_ts else "human"


def _mask_snapshot_text(text: str) -> str:
    masked = pii.mask_cards(pii.mask_emails(text))
    for _ in range(3):
        masked = sayd.mask_phones(masked)
        if not next(sayd._phone_candidates(masked), None):
            return sayd._quote_reserved_lines(masked)
    return _HIDDEN


def _decoded(message: dict) -> str:
    raw = _ANGLE.sub(_LINK, context._message_text(message))
    return _ANGLE.sub(_LINK, _PIECES.sub(_decode_piece, raw))


def risk_class(message: dict) -> str:
    """The strictest class of what Slack sent and what the model reads: a forwarded post has
    no text of its own, and encoded text is decoded for the model."""
    try:
        texts = (context._message_text(message), _decoded(message).replace("\0", " "))
    except Exception:  # noqa: BLE001 - unreadable text is hidden from the model too
        return classify.CLASSES[0]
    return min(map(classify.classify, texts), key=classify.CLASSES.index)


def _render(message: dict, kind: str) -> bytes:
    label = {"trigger": "Жалоба", "human": "Участник", "bot": "Ответ бота"}[kind]
    try:
        text = _decoded(message)
        if not text or text in ACK_TEXTS:
            return b""
        masked = _mask_snapshot_text(text)
        allowed = _TOKEN.sub(_allow_token, masked)
        return f"{label}: {_RESIDUE.sub(pii.NUMBER_MASK, allowed)}\n\n".encode()
    except Exception:  # noqa: BLE001 - a bad message must not block the work item
        return f"{label}: {_HIDDEN}\n\n".encode()


def _fit(rows, budget: int):
    """Keep a suffix within the byte budget."""
    used = 0
    kept = deque()
    for row in rows:
        kept.append(row)
        used += len(row[1])
        while used > budget:
            used -= len(kept.popleft()[1])
    return kept, used


def _clip_trigger(trigger: bytes) -> bytes:
    if len(trigger) <= MAX_BYTES:
        return trigger
    return trigger[:MAX_BYTES - len(TRUNCATED)].decode("utf-8", "ignore").encode() + TRUNCATED


def last_human_ts(replies, *, channel: str, thread_ts: str, trigger_ts: str,
                  bot_user: str) -> float | None:
    """The newest HUMAN message ts (the trigger included) from the RAW pages.

    Read BEFORE the snapshot's clipping: the 32 KiB budget may drop old
    messages, but the quiet window must see the freshest human message, so
    this walks the same pages without trimming. Bot replies and
    non-content messages never count. None when the thread shows no human
    message at all; a broken page walk raises SlackError so the caller
    fails closed (the item waits, no attempt is spent).
    """
    newest = None
    cursor = None
    seen = set()
    for _ in range(MAX_PAGES):
        messages, cursor = unpack_replies(replies(channel, thread_ts, PAGE_SIZE, cursor))
        for message in messages:
            if not isinstance(message, dict):
                continue
            if _message_kind(message, bot_user, trigger_ts) not in ("trigger", "human"):
                continue
            raw = message.get("ts")
            if not isinstance(raw, str):
                continue
            try:
                ts = float(raw)
            except ValueError:
                continue
            if newest is None or ts > newest:
                newest = ts
        if not cursor:
            return newest
        if cursor in seen:
            raise SlackError()
        seen.add(cursor)
    raise SlackError()  # a walk that never ends proves nothing about quiet


def snapshot(replies, *, channel: str, thread_ts: str, trigger_ts: str, bot_user: str) -> bytes | None:
    """Keep the trigger, drop oldest bot replies first, preserve Slack order."""
    trigger = None
    kept = {"human": deque(), "bot": deque()}
    cursor = None
    seen = set()
    order = 0
    for _ in range(MAX_PAGES):
        messages, cursor = unpack_replies(replies(channel, thread_ts, PAGE_SIZE, cursor))
        for message in messages:
            if not isinstance(message, dict):
                continue
            kind = _message_kind(message, bot_user, trigger_ts)
            if kind is None or not (body := _render(message, kind)):
                continue
            order += 1
            if kind == "trigger":
                trigger = (order, _clip_trigger(body))
            else:
                kept[kind].append((order, body))
        for kind, rows in kept.items():
            kept[kind], _ = _fit(rows, MAX_BYTES)
        if not cursor:
            break
        if cursor in seen:
            return None
        seen.add(cursor)
    else:
        return None
    if trigger is None:
        return None
    budget = MAX_BYTES - len(trigger[1])
    humans, used = _fit(kept["human"], budget)
    bots, _ = _fit(kept["bot"], budget - used)
    return b"".join(body for _, body in sorted([trigger, *humans, *bots]))
