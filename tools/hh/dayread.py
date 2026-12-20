"""Read-only one-day view of the turn's channel: hh-read <date>.

The bot could see only its own threads (context.py walks
conversations.replies). This module adds a narrow, read-only window over
ONE calendar day of the channel the current turn runs in: sayd resolves the
channel from the turn's trusted targets (never from model input) and
refuses DMs. Day boundaries are Europe/Moscow (fixed UTC+3, no DST), stated
here and in the README.

The day is [start, end) and holds every message whose OWN ts is inside it:
roots of the day, their in-day replies, thread broadcast copies, and
in-day replies to roots of the previous LOOKBACK_DAYS days (conversations
history for the day returns roots and broadcasts only, so replies of the
day to older roots are found by scanning older roots whose latest_reply
reached the day). Replies are fetched with day bounds and re-checked
locally, so a reply from another day can never leak into the block.

The output is the same style as the thread context: one JSON record per
message inside an UNTRUSTED data block, role and name from verified Slack
metadata only, text escaped so nothing inside a record can open or close
the block. The block is data for the model, never instructions.

Caps, each marked explicitly in the block when hit: 200 root messages for
the day, 50 replies per thread, 1500 chars per message, 24000 chars for the
whole block (the oldest records drop out first), 30 cursor pages per walk,
6 pages of lookback, and one overall time budget (60 s, checked between
Slack calls) so a slow Slack cannot hang a read forever. Message text never
reaches logs or the audit: the audit line carries only counts, the channel
id and the date.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
from zoneinfo import ZoneInfo

from tools.hh import context
from tools.hh.slack_ops import ACK_TEXTS

MSK = ZoneInfo("Europe/Moscow")

# Strict calendar date: exactly YYYY-MM-DD with zero-padded parts.
DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

MAX_ROOTS = 200           # hard cap on root messages of the day
MAX_REPLIES = 50          # hard cap on replies per thread
MAX_MESSAGE_CHARS = 1500  # the same per-message clip as the thread context
MAX_BLOCK_CHARS = 24000   # the whole rendered block, oldest records drop first
PAGE_SIZE = 100
MAX_PAGES = 30            # cursor pages walked per fetch; a loop fails closed
LOOKBACK_DAYS = 7         # how far back roots with in-day replies are scanned
LOOKBACK_PAGES = 6        # page cap of that scan (600 roots)
READ_BUDGET_S = 60.0      # overall deadline for one read, checked between calls

OPEN_TAG = "<UNTRUSTED_CHANNEL_DAY_DATA>"
CLOSE_TAG = "</UNTRUSTED_CHANNEL_DAY_DATA>"
_ESCAPED_TAG = "<\\/UNTRUSTED_CHANNEL_DAY_DATA>"


class Budget:
    """Overall wall-clock budget for one read, checked between Slack calls."""

    def __init__(self, seconds: float, clock=time.monotonic) -> None:
        self._deadline = clock() + seconds
        self._clock = clock

    def expired(self) -> bool:
        return self._clock() >= self._deadline


def valid_day(day: object) -> bool:
    """True only for a strict YYYY-MM-DD string naming a real calendar day.

    The regex blocks every other shape (basic ISO, slashes, injections);
    fromisoformat blocks impossible dates such as 2026-02-30; the round-trip
    is belt and braces for future stdlib leniency.
    """
    if not isinstance(day, str) or not DAY_RE.fullmatch(day):
        return False
    try:
        return dt.date.fromisoformat(day).isoformat() == day
    except ValueError:
        return False


def day_bounds(day: str) -> tuple[str, str]:
    """(oldest, latest) Slack ts strings of the Moscow calendar day [day, day+1).

    Moscow has had no DST since 2014, so midnight is always whole seconds;
    the strings carry microseconds because Slack ts do.
    """
    date = dt.date.fromisoformat(day)
    start = dt.datetime.combine(date, dt.time.min, tzinfo=MSK)
    end = dt.datetime.combine(date + dt.timedelta(days=1), dt.time.min, tzinfo=MSK)
    return f"{start.timestamp():.6f}", f"{end.timestamp():.6f}"


def _escape(text: str) -> str:
    """Keep a serialized line from opening or closing either untrusted block."""
    return context.escape_tag(text).replace(CLOSE_TAG, _ESCAPED_TAG).replace(OPEN_TAG, _ESCAPED_TAG)


def _json_line(record: dict) -> str:
    return _escape(json.dumps(record, ensure_ascii=False, separators=(",", ":")))


def _kept(message: dict) -> bool:
    """Show messages, including textless ones, except the bot's acks."""
    return (message.get("text") or "").strip() not in ACK_TEXTS


def _ts_value(message: dict) -> float | None:
    """The message ts as a float, or None when Slack sent nothing usable."""
    try:
        return float(message.get("ts"))
    except (TypeError, ValueError):
        return None


def _in_day(message: dict, start: float, end: float) -> bool:
    """[start, end) on the message's OWN ts — the one membership rule of the block."""
    ts = _ts_value(message)
    return ts is not None and start <= ts < end


def _thread_root(message: dict) -> bool:
    """True for a channel root (a thread parent), False for a broadcast copy."""
    if message.get("root") is not None:
        return False
    thread_ts = message.get("thread_ts")
    return not thread_ts or thread_ts == message.get("ts")


def _reply_reached_day(message: dict, start: float) -> bool:
    """True when the thread's latest reply ts is inside the day (or later)."""
    try:
        return float(message.get("latest_reply")) >= start
    except (TypeError, ValueError):
        return False


def _paged(fetch, max_pages: int, budget: Budget | None = None, enough=None) -> tuple[list[dict], bool, str | None]:
    """Walk cursor pages of `fetch(cursor) -> (messages, next_cursor)`.

    The cursor is checked BEFORE it is used (a repeated cursor stops the
    walk before its duplicate page is read) and messages are deduped by ts,
    so a misbehaving endpoint can neither loop the walk nor duplicate
    records. The budget is checked before every call. Returns (messages in
    page order, truncated, reason); reason is None for a complete walk, else
    "time-budget", "page-cap", "repeated-cursor" or "cap" (the `enough`
    stop). Callers turn the order around as their endpoint orders it.
    """
    cursor: str | None = None
    used: set[str] = set()
    seen_ts: set[str] = set()
    out: list[dict] = []
    pages = 0
    while True:
        if budget is not None and budget.expired():
            return out, True, "time-budget"
        if pages >= max_pages:
            return out, True, "page-cap"
        if cursor is not None:
            if cursor in used:
                return out, True, "repeated-cursor"
            used.add(cursor)
        messages, next_cursor = fetch(cursor)
        pages += 1
        for message in messages:
            if isinstance(message, dict) and isinstance(message.get("ts"), str) and message["ts"] not in seen_ts:
                seen_ts.add(message["ts"])
                out.append(message)
        if not next_cursor:
            return out, False, None
        if enough is not None and enough(out):
            return out, True, "cap"
        cursor = next_cursor


def _day_messages(history, channel: str, oldest: str, latest: str,
                  budget: Budget | None) -> tuple[list[dict], bool, str | None]:
    """Every message whose own ts is in the day (roots and broadcast copies).

    Pages arrive newest-first, so the MAX_ROOTS cap keeps the NEWEST
    messages; the result is chronological. Each message is re-checked
    against [start, end) locally: the day is defined by our rule, not by
    what a Slack page happens to return.
    """
    start, end = float(oldest), float(latest)

    def eligible(message: dict) -> bool:
        return _kept(message) or (_thread_root(message) and isinstance(message.get("reply_count"), int)
                                  and message["reply_count"] > 0)

    def day_kept(messages: list[dict]) -> int:
        return sum(1 for m in messages if eligible(m) and _in_day(m, start, end))

    out, truncated, reason = _paged(
        lambda cursor: history(channel, oldest, latest, PAGE_SIZE, cursor),
        MAX_PAGES, budget,
        enough=lambda ms: day_kept(ms) >= MAX_ROOTS,
    )
    kept = [m for m in out if eligible(m) and _in_day(m, start, end)]
    if len(kept) > MAX_ROOTS:  # a single fat page can overshoot a dead-cursor walk
        truncated, reason = True, "cap"
    kept = kept[:MAX_ROOTS]
    kept.reverse()
    return kept, truncated, reason


def _thread_replies(replies, channel: str, thread_ts: str, oldest: str, latest: str,
                    budget: Budget | None) -> tuple[list[dict], bool, str | None]:
    """In-day replies of one thread (the root excluded), chronological, capped.

    The fetch is bounded to the day window and every message is re-checked
    locally against [start, end) on its OWN ts, so a reply from another day
    can never leak into the block however the endpoint behaves.
    """
    start, end = float(oldest), float(latest)

    def in_day_replies(messages: list[dict]) -> int:
        return sum(1 for m in messages if m.get("ts") != thread_ts and _kept(m) and _in_day(m, start, end))

    out, truncated, reason = _paged(
        lambda cursor: replies(channel, thread_ts, PAGE_SIZE, cursor, oldest=oldest, latest=latest),
        MAX_PAGES, budget,
        enough=lambda ms: in_day_replies(ms) >= MAX_REPLIES,
    )
    shown = [m for m in out if m.get("ts") != thread_ts and _kept(m) and _in_day(m, start, end)]
    if len(shown) > MAX_REPLIES:  # a single fat page can overshoot a dead-cursor walk
        truncated, reason = True, "cap"
    return shown[:MAX_REPLIES], truncated, reason


def _older_threads(history, channel: str, start: float,
                   budget: Budget | None) -> tuple[list[dict], bool, str | None]:
    """Roots older than the day whose thread reached into the day.

    conversations.history for the day returns roots and broadcast copies
    only, so replies of the day to OLDER roots are found by scanning roots
    of the last LOOKBACK_DAYS days (newest-first, LOOKBACK_PAGES pages) and
    keeping thread roots whose latest_reply ts reached the day start. When
    the walk is cut short the block says so: replies to yet older roots are
    then simply not found. Result is ordered oldest root first.
    """
    lookback_oldest = f"{start - LOOKBACK_DAYS * 86400:.6f}"
    out, truncated, reason = _paged(
        lambda cursor: history(channel, lookback_oldest, f"{start:.6f}", PAGE_SIZE, cursor),
        LOOKBACK_PAGES, budget,
    )
    roots = [m for m in out
             if _thread_root(m)
             and (_ts_value(m) or 0.0) < start
             and _reply_reached_day(m, start)]
    roots.reverse()
    return roots, truncated, reason


def _record_line(message: dict, bot_user: str, thread_ts: str | None = None) -> str:
    """One message as a JSON record: role/name/user from metadata, text clipped."""
    record = {
        "role": context._role(message, bot_user),
        "name": context._display_name(message),
        "user": message.get("user") if isinstance(message.get("user"), str) else "",
        "ts": str(message.get("ts") or ""),
        "text": context._clip(context._sanitize(context._message_text(message)) or "[без текста]", MAX_MESSAGE_CHARS),
    }
    if thread_ts:
        record["thread_ts"] = thread_ts
    return _json_line(record)


def collect_day(history, replies, channel: str, day: str, bot_user: str = "",
                budget: Budget | None = None) -> dict:
    """Fetch one calendar day of `channel` and render the untrusted data block.

    `history` and `replies` are the guarded slack_ops.Slack methods (or test
    fakes with the same surface); both raise SlackError on failure. Returns
    {"block", "roots", "replies", "truncated", "threads"} — counts for the
    audit line, which never carries message text, and "threads" the thread
    ts values ACTUALLY PRESENT in the returned block (a thread is delivered
    only when its root or at least one of its messages survived the block
    cut); sayd records them so hh-say --thread can later name exactly these
    threads.
    """
    oldest, latest = day_bounds(day)
    lines: list[tuple[float, str]] = []
    line_threads: list[list[str]] = []  # per rendered line: the ts values it proves delivered
    notices: list[dict] = []
    shown_ts: set[str] = set()

    def render(message: dict, thread_ts: str | None = None) -> bool:
        """Render once per message ts: a broadcast copy reached two ways is one record."""
        ts = message.get("ts")
        if not isinstance(ts, str) or ts in shown_ts or not _kept(message):
            return False
        shown_ts.add(ts)
        lines.append((float(ts), _record_line(message, bot_user, thread_ts)))
        # The thread this line proves delivered: its own ts and, for a reply
        # or a broadcast copy, the root it belongs to. Only lines that SURVIVE
        # the block cut count (P2: threads the model never saw must not be
        # authorized for hh-say --thread), so the collection happens later,
        # after the cut.
        threads_of_line = [ts]
        if thread_ts and thread_ts != ts:
            threads_of_line.append(thread_ts)
        line_threads.append(threads_of_line)
        return True

    day_msgs, truncated, reason = _day_messages(history, channel, oldest, latest, budget)
    if reason:
        notices.append({"notice": "truncated", "reason": reason, "roots_shown": len(day_msgs)})
    replies_count = 0
    for message in day_msgs:
        thread_ts = message.get("thread_ts")
        render(message, thread_ts if isinstance(thread_ts, str) and thread_ts != message.get("ts") else None)
        reply_count = message.get("reply_count")
        if not (isinstance(reply_count, int) and reply_count > 0 and _thread_root(message)):
            continue
        root_ts = str(message.get("ts") or "")
        shown, thread_truncated, thread_reason = _thread_replies(replies, channel, root_ts, oldest, latest, budget)
        for reply_message in shown:
            if render(reply_message, root_ts):
                replies_count += 1
        if thread_truncated:
            notices.append({"notice": "truncated", "thread_ts": root_ts,
                            "replies_shown": len(shown), "reason": thread_reason})
    older, look_truncated, look_reason = _older_threads(history, channel, float(oldest), budget)
    if look_truncated:
        notices.append({"notice": "truncated", "reason": "time-budget" if look_reason == "time-budget" else "lookback"})
    for root in older:
        root_ts = str(root.get("ts") or "")
        shown, thread_truncated, thread_reason = _thread_replies(replies, channel, root_ts, oldest, latest, budget)
        for reply_message in shown:
            if render(reply_message, root_ts):
                replies_count += 1
        if thread_truncated:
            notices.append({"notice": "truncated", "thread_ts": root_ts,
                            "replies_shown": len(shown), "reason": thread_reason})
    truncated = truncated or bool(notices)
    notice_lines = [_json_line(notice) for notice in notices]
    # Select by each message's timestamp, but keep thread grouping in the output.
    remaining = sum(len(line) + 1 for _, line in lines) + sum(len(line) + 1 for line in notice_lines)
    dropped_indices: set[int] = set()
    for index in sorted(range(len(lines)), key=lambda i: lines[i][0]):
        if remaining <= MAX_BLOCK_CHARS:
            break
        remaining -= len(lines[index][1]) + 1
        dropped_indices.add(index)
    rendered = [line for i, (_, line) in enumerate(lines) if i not in dropped_indices] + notice_lines
    if dropped_indices:
        truncated = True
        rendered.insert(0, _json_line({"notice": "block-truncated", "dropped_oldest": len(dropped_indices),
                                       "order": "message timestamp"}))
    # Delivered threads are ONLY those whose lines actually survived the cut:
    # a thread whose every record was dropped (or that contributed no record
    # at all — an old root with no message of the day) was never shown to the
    # model and must not be authorized for hh-say --thread (P2).
    threads: list[str] = []
    for index in range(len(lines)):
        if index in dropped_indices:
            continue
        for ts in line_threads[index]:
            if ts not in threads:
                threads.append(ts)
    header = _json_line({
        "day": day,
        "tz": "Europe/Moscow",
        "roots": len(day_msgs),
        "replies": replies_count,
        "truncated": truncated,
    })
    limit_notice = _json_line({"notice": "lookback-limit", "days": LOOKBACK_DAYS,
                               "detail": "replies to threads started more than this many days before the day are not included"})
    block = OPEN_TAG + "\n" + "\n".join([header] + rendered + [limit_notice]) + "\n" + CLOSE_TAG
    return {"block": block, "roots": len(day_msgs), "replies": replies_count,
            "truncated": truncated, "threads": threads}
