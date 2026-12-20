"""Catch-up pass: nothing said while Socket Mode was disconnected is lost.

Socket Mode delivers events only over a live connection; whatever happens
while the listener is down (restart, network drop) never arrives as an
event. This module is the code-only safety net (owner decision 20.11.2026):
right after the listener connects, and then every 10 minutes inside the
listener process, it re-reads the intake channels' history strictly newer
than a per-channel watermark stored in state.db, and the replies of the
threads the bot served in the last 7 days strictly newer than each
thread's own durable reply cursor, and feeds every candidate through the
SAME admission path (listener.handle_envelope) with a synthetic event key
`catchup:<channel>:<ts>` — so the channel+ts claim dedups against live
events and no message is ever answered twice.

Rules:
- no model call unless something new is found: admission decides, this
  module only re-delivers what Slack already holds;
- the first run without a watermark starts from "now minus 1 hour": old
  history is never replayed;
- the watermark advances only after the batch is handled; a Slack error
  logs the exception TYPE only (the never-log-text rule), keeps the
  watermark and retries on the next tick;
- a page cap and a time budget bound every pass. history comes newest
  first, so a capped walk only ever sees the newest pages: the watermark
  stays where it was (it is never moved past a message this pass did not
  read) and the pass persists a resume point (resume_latest = oldest ts
  fetched, high_mark = newest ts fetched) in state.db. The next pass walks
  [watermark, resume_latest) first and keeps lowering the resume point
  until that older window completes; then the watermark jumps to high_mark,
  the resume point is cleared, and the following pass (and live events)
  cover everything newer. Re-reading is harmless — the durable channel+ts
  claim turns every copy into "duplicate" — while moving the watermark
  past an unread message would lose it for ever. Whether the cap left
  messages behind is decided by the CURSOR, never by the page length:
  Slack may return fewer than `limit` messages on a page that still has a
  next cursor;
- a thread that becomes served WHILE the pass runs — handling the history
  batch itself may register one (a missed root is queued and the listener
  acks it in its own thread), and so may a live event — needs no special
  case: the registration writes the thread's reply_cursor (r7-B), the ts
  of the message that made the bot join (the trigger), and the NEXT pass
  walks the thread from that cursor. Replies older than the trigger were
  never addressed to the bot and never become requests; replies after it
  are read even when the channel watermark has already passed them, so
  nothing waits on the watermark;
- the thread walk is bounded by the page cap and the budget like the
  history walk, but its progress is its OWN cursor: conversations.replies
  serves the earliest messages of the time range first, so after every
  page whose messages all landed in the inbox AND settled (queued,
  duplicate of a decided row, deliberately ignored - r8: a row that merely
  sits pending in the inbox is NOT settled) the cursor advances to that
  page's newest ts in one transaction. A walk stopped by the cap, the
  budget or a failure simply continues from the cursor next pass —
  progress is guaranteed, and re-reading is harmless anyway (the durable
  channel+ts claim turns every copy into "duplicate");
- a read error on one served thread never aborts the channel pass: the
  batch already fetched is still handled and the other threads still run.
  The Slack error codes thread_not_found / message_not_found /
  channel_not_found (by code only, never message text) mean the thread is
  gone for good: it is forgotten and counts as settled. Any other error is
  transient: the thread is kept and its cursor stays, so the next tick
  retries it — the channel watermark no longer waits for threads at all;
- on start and on every tick the turn runner is started for every profile
  with queued rows, so a request left by a stopped listener is answered
  without waiting for a new message (delivery is at-least-once: a crash
  may answer twice, never lose);
- a message whose admission decision is not a settled one (queued,
  duplicate, deliberately ignored) also holds the watermark back, so no
  message is ever passed without being either queued or deliberately
  ignored;
- the audit carries counts only (channel id, found, queued): no message
  text ever (the audit-without-text rule).
"""
from __future__ import annotations

import logging
import threading
import time

from tools.hh import roles
from tools.hh.safelog import log_exc
from tools.hh.slack_ops import SlackError

logger = logging.getLogger("hh")

CATCHUP_INTERVAL_S = 600.0   # one pass every 10 minutes inside the listener
FIRST_WINDOW_S = 3600.0      # no watermark yet: start from now minus 1 hour
THREAD_WINDOW_S = 7 * 86400.0  # threads the bot served in the last 7 days
PAGE_SIZE = 200
MAX_PAGES = 5                # page cap per walk (history or one thread)
BUDGET_S = 30.0              # wall-clock budget per pass, checked between pages

# Decisions that settle a message: it was queued, it was already handled
# (duplicate), admission deliberately ignored it (or the small-talk
# prefilter skipped it, 26.11.2026), or it exhausted its
# attempts and is recorded in failed_requests (visible in `status` — a
# contract end-state, r8: without it the walk would re-file the same
# message every tick and grow failed_requests for ever). Anything else (a
# failure the caller could not queue yet) keeps the watermark back.
SETTLED_DECISIONS = frozenset({
    "inboxed", "queued", "duplicate", "ignored", "not-model", "service", "failed",
    "prefiltered", "watch-skip", "watch-log", "watch-candidate",
})

# Slack error codes that mean a served thread is gone for good: the thread
# is forgotten and counts as settled. Classified by exact code only — never
# by matching message text (the never-log-text rule).
GONE_ERROR_CODES = frozenset({
    "thread_not_found", "message_not_found", "channel_not_found",
})


def _micro(ts: object) -> int | None:
    """Exact microsecond integer of a Slack ts ("secs.micros"), or None.

    Parsed by hand (no float): 1.7e9 seconds need more precision than a
    float comparison would keep honest at the microsecond scale.
    """
    if not isinstance(ts, str) or not ts:
        return None
    parts = ts.split(".")
    if len(parts) > 2 or not parts[0].isdigit():
        return None
    fraction = parts[1] if len(parts) > 1 else ""
    if fraction and not fraction.isdigit():
        return None
    fraction = (fraction + "000000")[:6]
    return int(parts[0]) * 1_000_000 + int(fraction)


def _ts_str(micro: int) -> str:
    """The "secs.micros" string of a microsecond watermark."""
    return f"{micro // 1_000_000}.{micro % 1_000_000:06d}"


def _error_code(exc: BaseException) -> str | None:
    """The Slack error code a SlackError carries, when it carries one.

    The adapter extracts the exact `error` field of the API response into
    SlackError.code; only that attribute counts, so free text can never be
    mistaken for a code.
    """
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code else None


def _candidate(message: object, bot_user: str) -> bool:
    """A message that could carry a request: human, content subtype, sane ts.

    Bot and app messages are never candidates (the owner rule for history:
    bots do not open turns here); everything else still faces the full
    admission path — role, authority, dedupe — inside handle_envelope.
    """
    if not isinstance(message, dict) or not roles.is_content_message(message):
        return False
    user = message.get("user")
    if not isinstance(user, str) or not user or user == bot_user:
        return False
    if any(key in message for key in ("bot_id", "app_id", "bot_profile")):
        return False
    return _micro(message.get("ts")) is not None


def _event(message: dict, channel: str) -> dict:
    """A live-shaped message event rebuilt from a history/replies record.

    The channel and its kind come from our own trusted scan, never from the
    payload; everything else (ts, thread_ts, user, text, subtype) is the
    Slack record as delivered by conversations.history/replies.
    """
    event = dict(message)
    event["type"] = "message"
    event["channel"] = channel
    event["channel_type"] = "im" if channel.startswith("D") else "channel"
    return event


class CatchUp:
    """Periodic catch-up scanner; one instance lives in the listener process."""

    def __init__(self, *, store, audit, poster, routes, handle, bot_user,
                 now=time.time, interval_s=CATCHUP_INTERVAL_S) -> None:
        self.store = store
        self.audit = audit
        self.poster = poster
        self.routes = routes
        self.handle = handle  # listener.handle_envelope(event_key, event)
        self.bot_user = bot_user
        self._now = now
        self._interval_s = interval_s
        self._stop = threading.Event()
        self._pass_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # --- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        """First pass right away, then one pass per interval; never overlaps."""
        self._thread = threading.Thread(target=self._loop, name="hh-catchup", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the timer; an in-flight pass may outlive the join.

        A pass that is still inside a model turn when the timeout expires is
        simply cut off with the process. That loses nothing: the turn runner
        removes a request from the queue only after its turn finished (P2),
        so the next start answers it.
        """
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _loop(self) -> None:
        while True:
            if self._pass_lock.acquire(blocking=False):
                try:
                    self.run_pass()
                except Exception as exc:  # noqa: BLE001 - never kill the timer thread
                    log_exc(logger, "catchup pass", exc)  # exception type only
                finally:
                    self._pass_lock.release()
            # else: an externally driven pass is still running; skip this tick
            if self._stop.wait(self._interval_s):
                return

    # --- one pass ----------------------------------------------------------
    def run_pass(self) -> list[dict]:
        """Scan everything once; returns and audits the per-channel counts."""
        start = self._now()
        latest_micro = round(start * 1e6)
        default_oldest = round((start - FIRST_WINDOW_S) * 1e6)
        deadline = start + BUDGET_S
        scans: dict[str, dict] = {
            channel: {"history": True, "threads": set()}
            for channel in roles.intake_channels(self.routes)
        }
        watch_floor: int | None = None
        for channel in self._watch_channels():
            scans.setdefault(channel, {"history": True, "threads": set()})["watch"] = True
        mark = self.store.watch_enabled_mark()
        if mark is not None:
            watch_floor = round(mark * 1e6)
        self._watch_floor = watch_floor
        for channel, thread_ts in self.store.recent_served_threads(start - THREAD_WINDOW_S):
            scans.setdefault(channel, {"history": False, "threads": set()})["threads"].add(thread_ts)
        lines = []
        for channel in sorted(scans):
            try:
                line = self._scan_channel(channel, scans[channel], latest_micro, default_oldest, deadline)
            except SlackError:
                # Slack/HTTP failed: the type is already logged by slack_ops;
                # keep the watermark, retry on the next tick.
                self.audit.record("catchup-error", channel=channel, error="SlackError")
                continue
            lines.append(line)
            self.audit.record("catchup", channel=channel, found=line["found"], queued=line["queued"])
        return lines

    def _watch_channels(self) -> list[str]:
        """Watched channels for this pass (26.11.2026): the explicit list, plus
        every channel the bot is a member of when `all_member_channels` is on.

        Excluded and intake channels never come back (intake keeps its own
        scan). A failing channel listing only drops the member channels for
        this pass; the explicit list still runs.
        """
        from tools.hh import watch

        cfg = watch.settings(self.routes)
        if not cfg.enabled:
            return []
        found = set(cfg.channels)
        if cfg.all_member_channels:
            lister = getattr(self.poster, "member_channels", None)
            if lister is not None:
                try:
                    found |= set(lister())
                except SlackError:
                    self.audit.record("catchup-error", channel="watch-list", error="SlackError")
        return sorted(channel for channel in found if cfg.watches(channel))

    def _scan_channel(self, channel: str, entry: dict, latest_micro: int,
                      default_oldest: int, deadline: float) -> dict:
        oldest = self.store.catchup_watermark(channel)
        if oldest is None:
            oldest = default_oldest
        floor = getattr(self, "_watch_floor", None)
        if entry.get("watch"):
            # Watch mode never replays history older than the moment it was
            # switched on (the durable mark in state.db); without the mark
            # yet, nothing older than now is read.
            oldest = max(oldest, floor if floor is not None else latest_micro)
        resume = self.store.catchup_resume(channel)
        if resume is not None and resume[0] <= oldest:
            # Stale point (the watermark already covers it, e.g. a crash
            # between advancing the watermark and clearing the resume):
            # self-heal instead of walking an inverted window.
            self.store.clear_catchup_resume(channel)
            resume = None
        batch: list[tuple[int, dict]] = []
        complete = True
        # The cap/budget stopped a walk that still carried a next cursor —
        # the cursor decides this, never the page length: Slack may return
        # fewer than `limit` messages with more behind them.
        progressed = False
        low: int | None = None  # oldest in-window ts the history walk fetched
        high: int | None = None  # newest in-window ts the history walk fetched
        if entry["history"]:
            # A capped pass left a resume point: walk [watermark,
            # resume_latest) first. Messages newer than the resume point wait
            # for the following pass (and live events).
            top = (resume[0] - 1) if resume is not None else latest_micro
            messages, done, more_behind = self._walk(
                lambda cursor, _top=top: self.poster.history(
                    channel, _ts_str(oldest), _ts_str(_top), PAGE_SIZE, cursor),
                oldest, top, deadline)
            complete = done
            progressed = (not done) and more_behind
            low = min((micro for micro, _message in messages), default=None)
            high = max((micro for micro, _message in messages), default=None)
            batch += messages
        by_ts: dict[int, dict] = {micro: message for micro, message in batch}
        found, queued, settled = self._admit(channel, by_ts)
        # Served threads walk their OWN durable cursor (r7-B), not the
        # channel watermark: every fully filed replies page advances the
        # cursor, so a capped or failed walk simply continues from it next
        # pass. The channel watermark below never waits for a thread.
        deadline = self._now() + BUDGET_S
        for thread_ts in sorted(entry["threads"]):
            if self._now() >= deadline:
                break
            thread_found, thread_queued, _status = self._walk_thread(
                channel, thread_ts, latest_micro, deadline)
            found += thread_found
            queued += thread_queued
        # The watermark moves only past messages that were read AND settled.
        # A capped walk never moves it past what it read; instead it leaves
        # a resume point so the next pass walks the older window first
        # (progress), and an unsettled message holds everything back until a
        # later pass retries it.
        if resume is not None:
            _resume_latest, high_mark = resume
            if complete and settled:
                # The older window finished: the read region ends at
                # high_mark. Everything newer belongs to the following pass.
                self.store.set_catchup_watermark(channel, high_mark)
                self.store.clear_catchup_resume(channel)
                return {"channel": channel, "found": found, "queued": queued}
            if progressed and settled and low is not None:
                # Still too deep: persist how far down this pass got.
                self.store.set_catchup_resume(channel, low, high_mark)
        elif complete and settled and not progressed:
            self.store.set_catchup_watermark(channel, latest_micro)
            return {"channel": channel, "found": found, "queued": queued}
        elif progressed and settled and low is not None:
            # The cap, not the data, stopped the walk on a full page:
            # messages are known to sit behind it. Persist the resume point
            # (oldest fetched, newest fetched) so the next pass walks the
            # older window instead of re-reading the newest pages for ever.
            self.store.set_catchup_resume(channel, low, high)
        self.store.set_catchup_watermark(channel, oldest)
        return {"channel": channel, "found": found, "queued": queued}

    def _walk_thread(self, channel: str, thread_ts: str, latest: int,
                      deadline: float) -> tuple[int, int, str]:
        """One served thread's replies from its durable cursor; (found, queued, status).

        The cursor is the ts of the message that made the bot join the
        thread (the trigger): replies older than it were never addressed
        to the bot, so they never become requests. conversations.replies
        serves the EARLIEST messages of the range first, so after every
        page whose messages all landed in the inbox the cursor advances to
        that page's newest ts in one transaction — a walk stopped by the
        page cap, the budget or a failure simply continues from the cursor
        next pass, and progress is guaranteed. Status: "done", "capped",
        "gone" (a Slack error code says the thread no longer exists: it is
        forgotten — retrying a deleted thread for ever would freeze the
        pass) or "transient" (any other failure: the thread is kept, the
        cursor stays, the next tick retries; the batch already fetched is
        still handled and dedup makes a re-read harmless).
        """
        cursor_ts = self.store.thread_reply_cursor(channel, thread_ts)
        start = _micro(cursor_ts) if cursor_ts else None
        if start is None:
            # A row no migration ever touched owes nothing older than this
            # pass: like the migration moment itself, it scans from now.
            start = latest
        oldest_str = _ts_str(start)  # one bound for the WHOLE walk: the
        # pagination cursor pins Slack's result set, so narrowing oldest
        # mid-walk would double-skip; the stored cursor advances between
        # passes instead.
        cursor = start
        found = queued = 0
        page: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            if self._now() >= deadline:
                return found, queued, "capped"
            try:
                messages, next_cursor = self.poster.replies(
                    channel, thread_ts, PAGE_SIZE, page,
                    oldest=oldest_str, latest=_ts_str(latest))
            except SlackError as exc:
                if _error_code(exc) in GONE_ERROR_CODES:
                    self.store.forget_thread(channel, thread_ts)
                    self.audit.record("catchup-thread-gone", channel=channel)
                    return found, queued, "gone"
                log_exc(logger, "catchup thread replies", exc)  # exception type only
                self.audit.record("catchup-thread-error", channel=channel,
                                  error=type(exc).__name__)
                return found, queued, "transient"
            newest = cursor
            page_settled = True
            for message in messages:
                micro = _micro(message.get("ts"))
                if micro is None or not cursor < micro <= latest:
                    continue  # the inclusive API bound re-serves ts == cursor
                newest = max(newest, micro)
                if not _candidate(message, self.bot_user):
                    continue
                found += 1
                decision = self.handle(
                    f"catchup:{channel}:{message.get('ts')}", _event(message, channel))
                if decision == "queued":
                    queued += 1
                elif decision not in SETTLED_DECISIONS:
                    # Filed durably but not decided (an older row holds it
                    # back, or its duplicate still sits in the inbox, r8):
                    # the cursor must not pass it - the live admission would
                    # otherwise treat the row as older than the trigger.
                    page_settled = False
            if not page_settled:
                # The walk STOPS at the first unsettled page (review r8.1):
                # a later, fully settled page must not advance the cursor
                # past this page's undecided messages either. The cursor
                # stays where it was and the next pass walks this page again
                # (re-reading is harmless: the durable claim dedups).
                return found, queued, "capped"
            if newest > cursor:
                # The page is fully filed AND settled — a message that could
                # not be filed would have raised out of this walk, leaving
                # the cursor where it was — so the cursor may pass it.
                self.store.advance_reply_cursor(channel, thread_ts, _ts_str(newest))
                cursor = newest
            if next_cursor is None:
                return found, queued, "done"
            if next_cursor in seen:
                return found, queued, "capped"  # a repeating cursor is a Slack anomaly: retry
            seen.add(next_cursor)
            page = next_cursor
        return found, queued, "capped"

    def _admit(self, channel: str, by_ts: dict[int, dict]) -> tuple[int, int, bool]:
        """Feed every candidate through the admission path; (found, queued, settled?)."""
        found = queued = 0
        settled = True
        for micro in sorted(by_ts):
            message = by_ts[micro]
            if not _candidate(message, self.bot_user):
                continue
            found += 1
            decision = self.handle(f"catchup:{channel}:{message.get('ts')}", _event(message, channel))
            if decision == "queued":
                queued += 1
            elif decision not in SETTLED_DECISIONS:
                settled = False
        return found, queued, settled

    def _walk(self, fetch, oldest: int, latest: int, deadline: float) -> tuple[list[tuple[int, dict]], bool, bool]:
        """Walk pages of one fetch.

        Returns (in-window messages, walked to the end?, more behind?):
        `more_behind` is True when the walk stopped (cap or budget) while
        the last fetched page still carried a next cursor — progress is
        decided by the cursor, never by the page length, because Slack may
        return fewer than `limit` messages on a page with more behind it.
        """
        out: list[tuple[int, dict]] = []
        cursor = None
        seen: set[str] = set()
        more_behind = False
        for _ in range(MAX_PAGES):
            if self._now() >= deadline:
                return out, False, more_behind
            messages, next_cursor = fetch(cursor)
            more_behind = next_cursor is not None
            for message in messages:
                micro = _micro(message.get("ts"))
                if micro is not None and oldest < micro <= latest:
                    out.append((micro, message))
            if next_cursor is None:
                return out, True, False
            if next_cursor in seen:
                return out, False, more_behind  # a repeating cursor is a Slack anomaly: retry
            seen.add(next_cursor)
            cursor = next_cursor
        return out, False, more_behind
