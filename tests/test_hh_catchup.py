"""Catch-up pass: a missed event is picked up exactly once, never twice.

Given/When/Then per case. Slack (history/replies) is a fake; the store, the
roles/admission rules and the catch-up scanner are real.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import dataclasses
import time
from pathlib import Path

from tools.hh import catchup as catchup_mod
from tools.hh import commands, listener, store as store_mod
from tools.hh.routing import load_routes
from tools.hh.slack_ops import SlackError

SHIPPED_ROUTES = load_routes(Path(__file__).resolve().parents[1] / "tools/hh/routes.toml")
BOT = "UBOT"
OWNER = _HH_OWNER
CHANNEL = _HH_INTAKE
SITE_CHANNEL = _HH_SITE
# Cursor/counting tests below model one intake channel, regardless of deployed routes.
ROUTES = {**SHIPPED_ROUTES, "intake": {"channels": [CHANNEL]}}

# A fixed, readable clock: 2026-11-21T12:00:00Z by rough magnitude.
NOW = 1_771_000_000.0


@dataclasses.dataclass
class FakeHistoryPoster:
    """history/replies canned pages; records the oldest/latest it was asked for."""

    history_pages: dict = dataclasses.field(default_factory=dict)   # channel -> [page, ...]
    replies_pages: dict = dataclasses.field(default_factory=dict)   # (channel, ts) -> [page, ...]
    history_calls: list = dataclasses.field(default_factory=list)   # (channel, oldest, latest)
    replies_calls: list = dataclasses.field(default_factory=list)  # (channel, thread_ts)
    replies_windows: list = dataclasses.field(default_factory=list)  # (channel, thread_ts, oldest, latest)
    fail_history_for: set = dataclasses.field(default_factory=set)  # channels that raise
    respect_window: bool = False  # filter pages to the asked [oldest, latest) window
    replies_error: object = None  # raised by every replies() call when set

    def history(self, channel, oldest, latest, limit, cursor=None):
        if channel in self.fail_history_for:
            raise SlackError()
        self.history_calls.append((channel, oldest, latest))
        pages = self.history_pages.get(channel) or []
        start = int(cursor or 0)
        page = list(pages[start]) if start < len(pages) else []
        if self.respect_window:
            lo, hi = catchup_mod._micro(oldest), catchup_mod._micro(latest)
            page = [message for message in page
                    if lo is not None and hi is not None
                    and lo < (catchup_mod._micro(message.get("ts")) or lo) <= hi]
        return page, (str(start + 1) if start + 1 < len(pages) else None)

    def replies(self, channel, thread_ts, limit, cursor=None, oldest=None, latest=None):
        if self.replies_error is not None:
            raise self.replies_error
        self.replies_calls.append((channel, thread_ts))
        self.replies_windows.append((channel, thread_ts, oldest, latest))
        pages = self.replies_pages.get((channel, thread_ts)) or []
        start = int(cursor or 0)
        page = list(pages[start]) if start < len(pages) else []
        return page, (str(start + 1) if start + 1 < len(pages) else None)


class HandleSpy:
    def __init__(self):
        self.calls = []

    def __call__(self, event_key, event):
        self.calls.append((event_key, event))
        return "queued"


class DedupHandleSpy(HandleSpy):
    """handle_envelope stand-in that honours the durable channel+ts claim."""

    def __init__(self):
        super().__init__()
        self.seen = set()
        self.decisions = []

    def __call__(self, event_key, event):
        self.calls.append((event_key, event))
        key = (event["channel"], event["ts"])
        decision = "duplicate" if key in self.seen else "queued"
        self.seen.add(key)
        self.decisions.append(decision)
        return decision


class AckingDedupHandle(DedupHandleSpy):
    """A handle that acks like the listener: a queued top-level message is
    answered in its own thread, which registers the thread (remember_thread
    with the trigger ts, r7-B) DURING the batch handling — exactly the moment
    a thread becomes served while the catch-up pass is running."""

    def __init__(self, store):
        super().__init__()
        self.store = store

    def __call__(self, event_key, event):
        decision = super().__call__(event_key, event)
        if decision == "queued" and not event.get("thread_ts"):
            self.store.remember_thread(
                event["channel"], event["ts"], "loyalty-intake",
                now=NOW, trigger_ts=event["ts"])
        return decision


class AuditSpy:
    def __init__(self):
        self.records = []

    def record(self, kind, **fields):
        self.records.append((kind, fields))


def make_catchup(tmp_path, *, poster=None, handle=None, routes=None, clock=None):
    st = store_mod.Store(tmp_path / "state.db")
    poster = poster or FakeHistoryPoster()
    handle = handle or HandleSpy()
    audit = AuditSpy()
    eng = catchup_mod.CatchUp(
        store=st, audit=audit, poster=poster, routes=routes or ROUTES,
        handle=handle, bot_user=BOT, now=clock or (lambda: NOW),
    )
    return eng, st, poster, handle, audit


def msg(ts, user="USTAFF77", text="пропали баллы", **over):
    message = {"ts": ts, "user": user, "text": text}
    message.update(over)
    return message


def ts(seconds: float) -> str:
    return f"{int(seconds)}.{int(round((seconds % 1) * 1e6)):06d}"


def test_shipped_routes_pick_up_missed_posts_in_both_intake_channels(tmp_path):
    eng, _, poster, handle, _ = make_catchup(tmp_path, routes=SHIPPED_ROUTES)
    stamp = ts(NOW - 60)
    poster.history_pages = {channel: [[msg(stamp)]] for channel in (CHANNEL, SITE_CHANNEL, "CUNKNOWN")}
    lines = eng.run_pass()
    assert {line["channel"]: line["queued"] for line in lines} == {CHANNEL: 1, SITE_CHANNEL: 1}
    assert {event["channel"] for _, event in handle.calls} == {CHANNEL, SITE_CHANNEL}


def test_missed_event_is_picked_up_exactly_once(tmp_path):
    # Given one staff message arrived while the listener was down
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    poster.history_pages = {CHANNEL: [[msg(ts(NOW - 60))]]}
    # When two passes run (the fake still returns the message)
    first = eng.run_pass()
    second = eng.run_pass()
    # Then it is handled once: the watermark moved past it, so the second
    # pass fetches nothing new and the handler saw exactly one event.
    assert [line["found"] for line in first] == [1]
    assert first[0]["queued"] == 1
    assert all(line["found"] == 0 for line in second)
    assert len(handle.calls) == 1
    key, event = handle.calls[0]
    assert key == f"catchup:{CHANNEL}:{ts(NOW - 60)}"
    assert event["channel"] == CHANNEL and event["type"] == "message"


def test_watermark_is_exclusive_on_the_next_pass(tmp_path):
    # A message exactly at the watermark boundary is not re-fed.
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    boundary = msg(ts(NOW - 60))
    poster.history_pages = {CHANNEL: [[boundary]]}
    eng.run_pass()
    st.set_catchup_watermark(CHANNEL, catchup_mod._micro(boundary["ts"]))
    handle.calls.clear()
    poster.history_pages = {CHANNEL: [[boundary, msg(ts(NOW - 30))]]}
    lines = eng.run_pass()
    # Only the newer message is a candidate; the boundary one is excluded.
    assert [line["found"] for line in lines] == [1]
    assert handle.calls[0][0] == f"catchup:{CHANNEL}:{ts(NOW - 30)}"


def test_live_event_then_catchup_of_the_ts_is_one_turn(tmp_path):
    # The same message delivered live and found by catch-up: the channel+ts
    # claim inside handle_envelope keeps it to exactly one turn.
    eng_listener, st, poster_l, runner, spy = _make_listener(tmp_path)
    live = {
        "type": "message", "channel": CHANNEL, "channel_type": "channel",
        "ts": ts(NOW - 60), "user": "USTAFF77", "text": "пропали баллы",
    }
    assert eng_listener.handle_envelope("EV-LIVE", live) == "queued"
    poster = FakeHistoryPoster()
    poster.history_pages = {CHANNEL: [[msg(ts(NOW - 60))]]}
    eng = catchup_mod.CatchUp(
        store=st, audit=AuditSpy(), poster=poster, routes=ROUTES,
        handle=eng_listener.handle_envelope, bot_user=BOT, now=lambda: NOW,
    )
    lines = eng.run_pass()
    # Then catch-up saw the message but admission answered "duplicate".
    assert lines[0]["found"] == 1 and lines[0]["queued"] == 0
    assert runner.calls == ["loyalty-intake"]  # exactly the one live turn
    assert st.queue_length("loyalty-intake") == 1


def _make_listener(tmp_path):
    from tests.test_hh_listener import AuditSpy, FakePoster, RunnerSpy

    st = store_mod.Store(tmp_path / "state.db")
    poster = FakePoster()
    runner = RunnerSpy()
    spy = AuditSpy()
    eng = listener.Listener(
        routes=ROUTES, bot_user=BOT, owner_id=OWNER, store=st, audit=spy,
        poster=poster, turn_runner=runner, day=lambda: "2026-11-21",
    )
    return eng, st, poster, runner, spy


def test_slack_error_keeps_the_watermark(tmp_path):
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    poster.history_pages = {CHANNEL: [[msg(ts(NOW - 60))]]}
    eng.run_pass()  # watermark advanced
    before = st.catchup_watermark(CHANNEL)
    # Given Slack starts failing
    poster.fail_history_for = {CHANNEL}
    lines = eng.run_pass()
    # Then the pass audits the error and the watermark is untouched.
    assert lines == []
    assert any(kind == "catchup-error" for kind, _ in audit.records)
    assert st.catchup_watermark(CHANNEL) == before


def test_first_run_without_watermark_never_replays_older_than_one_hour(tmp_path):
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    poster.history_pages = {CHANNEL: [[msg(ts(NOW - 7200)), msg(ts(NOW - 30))]]}
    lines = eng.run_pass()
    # The ask is bounded to [now-1h, now]: the local window filter drops the
    # two-hour-old message even though the fake returned it.
    _, oldest, latest = poster.history_calls[0]
    assert float(oldest) >= NOW - catchup_mod.FIRST_WINDOW_S
    assert float(latest) <= NOW
    assert lines[0]["found"] == 1
    assert handle.calls[0][0] == f"catchup:{CHANNEL}:{ts(NOW - 30)}"


def test_bot_and_lifecycle_messages_in_history_are_ignored(tmp_path):
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    poster.history_pages = {CHANNEL: [[
        msg(ts(NOW - 90), bot_id="BAPP"),                     # an app's message
        msg(ts(NOW - 80), user=BOT),                          # our own echo
        msg(ts(NOW - 70), subtype="channel_join"),            # a lifecycle event
        msg(ts(NOW - 60), subtype="message_changed"),         # an edit notice
        msg(ts(NOW - 50)),                                    # the one real complaint
    ]]}
    lines = eng.run_pass()
    assert lines[0]["found"] == 1 and lines[0]["queued"] == 1
    assert len(handle.calls) == 1


def test_served_threads_are_scanned_for_missed_follow_ups(tmp_path):
    # Given a thread the bot served inside the last 7 days
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    st.remember_thread(CHANNEL, ts(NOW - 300), "loyalty-intake", now=NOW - 300)
    poster.replies_pages = {(CHANNEL, ts(NOW - 300)): [
        [msg(ts(NOW - 240), user="USTRANGER", thread_ts=ts(NOW - 300), text="а баллы так и не пришли")],
    ]}
    lines = eng.run_pass()
    # Then the missed follow-up is fed with its thread context.
    assert lines[0]["found"] == 1 and lines[0]["queued"] == 1
    event = handle.calls[0][1]
    assert event["thread_ts"] == ts(NOW - 300)


def test_threads_older_than_seven_days_are_not_scanned(tmp_path):
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    st.remember_thread(CHANNEL, ts(NOW - 8 * 86400), now=NOW - 8 * 86400)
    poster.replies_pages = {(CHANNEL, ts(NOW - 8 * 86400)): [[msg(ts(NOW - 30))]]}
    eng.run_pass()
    # The old thread's replies were never walked (the intake history scan
    # still ran, which is a different call).
    assert poster.replies_calls == []
    assert handle.calls == []


def test_replies_before_the_trigger_never_become_requests(tmp_path):
    # r7-B: the bot was first mentioned in reply 30 of an old thread. The
    # thread's cursor is that trigger, so replies 1-29 (and the trigger
    # itself, already handled live) never become requests; only the replies
    # after it do.
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    root = ts(NOW - 8 * 86400)  # an old thread, served just now
    trigger = ts(NOW - 100)     # reply 30: the first mention of the bot
    st.remember_thread(CHANNEL, root, "loyalty-intake", now=NOW - 50, trigger_ts=trigger)
    poster.replies_pages = {(CHANNEL, root): [[
        msg(ts(NOW - 400), thread_ts=root, text="ответ 1"),
        msg(ts(NOW - 300), thread_ts=root, text="ответ 29"),
        msg(trigger, thread_ts=root, user=OWNER, text="<@UBOT> глянь"),
        msg(ts(NOW - 40), thread_ts=root, text="и баллы проверь"),
    ]]}
    lines = eng.run_pass()
    # Then only the reply after the trigger was fed, and the cursor moved
    # to it (the page completed).
    handled = [key for key, _event in handle.calls]
    assert handled == [f"catchup:{CHANNEL}:{ts(NOW - 40)}"]
    assert lines[0]["found"] == 1 and lines[0]["queued"] == 1
    assert st.thread_reply_cursor(CHANNEL, root) == ts(NOW - 40)


def test_thread_registered_between_passes_is_scanned_from_its_trigger(tmp_path):
    # r7-B: a thread registered while a pass ran (a missed root queued and
    # acked, or a live event answered) carries its own cursor: the NEXT
    # pass reads its replies after the trigger even when the channel
    # watermark has already passed them — the watermark no longer gates
    # replies at all.
    st = store_mod.Store(tmp_path / "state.db")
    poster = FakeHistoryPoster()
    handle = AckingDedupHandle(st)
    eng = catchup_mod.CatchUp(store=st, audit=AuditSpy(), poster=poster, routes=ROUTES,
                              handle=handle, bot_user=BOT, now=lambda: NOW)
    root_ts = ts(NOW - 300)
    reply_ts = ts(NOW - 240)
    poster.history_pages = {CHANNEL: [[msg(root_ts)]]}
    poster.replies_pages = {(CHANNEL, root_ts): [[
        msg(reply_ts, thread_ts=root_ts, text="баллы так и не пришли")]]}
    lines = eng.run_pass()
    # Then the first pass handled only the root: the thread was registered
    # (cursor = the trigger = the root) and the watermark moved to now.
    handled = [key for key, _event in handle.calls]
    assert handled == [f"catchup:{CHANNEL}:{root_ts}"]
    assert lines[0]["found"] == 1 and lines[0]["queued"] == 1
    assert st.thread_reply_cursor(CHANNEL, root_ts) == root_ts
    assert st.catchup_watermark(CHANNEL) == int(round(NOW * 1e6))
    # When the next pass runs, the reply — older than the watermark — is
    # still read from the thread's own cursor and answered exactly once.
    eng.run_pass()
    handled = [key for key, _event in handle.calls]
    assert handled == [f"catchup:{CHANNEL}:{root_ts}", f"catchup:{CHANNEL}:{reply_ts}"]
    assert handle.decisions == ["queued", "queued"]
    assert poster.replies_windows == [(CHANNEL, root_ts, root_ts, ts(NOW))]
    # And a later pass finds nothing new.
    eng.run_pass()
    assert len(handle.calls) == 2


def test_ratelimited_first_thread_walk_continues_from_the_cursor(tmp_path):
    # r7-B: a ratelimited first walk feeds nothing and keeps the cursor;
    # the next pass continues from it and nothing is lost — the cursor,
    # not the channel watermark, owns the thread's debt now.
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    root = ts(NOW - 3000)
    trigger = ts(NOW - 2500)  # the bot was mentioned in this old thread
    reply = ts(NOW - 400)     # a missed follow-up after the trigger
    st.remember_thread(CHANNEL, root, "loyalty-intake", now=NOW, trigger_ts=trigger)
    st.set_catchup_watermark(CHANNEL, catchup_mod._micro(ts(NOW - 60)))
    poster.history_pages = {CHANNEL: []}
    poster.replies_error = SlackError(code="ratelimited")

    eng.run_pass()  # the first walk fails: ratelimited

    # Then nothing was fed, the thread is kept and the cursor stayed.
    assert handle.calls == []
    assert st.known_thread(CHANNEL, root) is True
    assert st.thread_reply_cursor(CHANNEL, root) == trigger
    assert any(kind == "catchup-thread-error" for kind, _ in audit.records)

    # When the next pass runs with Slack healthy
    poster.replies_error = None
    poster.replies_pages = {(CHANNEL, root): [[
        msg(reply, thread_ts=root, text="баллы так и не пришли")]]}
    eng.run_pass()

    # Then the walk continued from the cursor and the missed reply was
    # answered exactly once.
    handled = [key for key, _event in handle.calls]
    assert handled == [f"catchup:{CHANNEL}:{reply}"]
    assert poster.replies_windows == [(CHANNEL, root, trigger, ts(NOW))]
    eng.run_pass()
    assert len(handle.calls) == 1


def test_audit_lines_carry_counts_only(tmp_path):
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    secret = "секретная жалоба с данными клиента"
    poster.history_pages = {CHANNEL: [[msg(ts(NOW - 60), text=secret)]]}
    eng.run_pass()
    catchup_lines = [fields for kind, fields in audit.records if kind == "catchup"]
    assert catchup_lines == [{"channel": CHANNEL, "found": 1, "queued": 1}]
    assert secret not in str(audit.records)


def test_capped_walk_never_skips_messages_behind_the_cap(tmp_path):
    # P1: conversations.history returns newest first. Advancing the watermark
    # to the oldest message of a capped page put every unread older message
    # behind it for ever, so the pass must keep the watermark instead.
    eng, st, poster, handle, audit = make_catchup(tmp_path, handle=DedupHandleSpy())
    poster.respect_window = True
    poster.history_pages = {CHANNEL: [
        [msg(ts(NOW - 60)), msg(ts(NOW - 300))],  # the newest page
        [msg(ts(NOW - 600))],                     # only reachable past the cap
    ]}
    start = int(round((NOW - catchup_mod.FIRST_WINDOW_S) * 1e6))
    original_pages = catchup_mod.MAX_PAGES
    catchup_mod.MAX_PAGES = 1  # walk only the first page
    try:
        for _ in range(3):
            eng.run_pass()
        # Then the watermark never moved past an unread message: the message
        # behind the cap stays ahead of it for the next tick.
        assert st.catchup_watermark(CHANNEL) == start
    finally:
        catchup_mod.MAX_PAGES = original_pages
    # When a pass has room for the whole window
    eng.run_pass()
    # Then the message behind the cap was finally handled — every message of
    # the window exactly once, none of them twice — and the resume walk ended
    # on its high mark: the page here is short but carries a cursor, and the
    # cursor (r5-A), not the page length, says there is more behind it. The
    # following pass takes the watermark to now.
    handled = [event["ts"] for _key, event in handle.calls]
    assert set(handled) == {ts(NOW - 60), ts(NOW - 300), ts(NOW - 600)}
    assert handle.decisions.count("queued") == 3
    assert st.catchup_resume(CHANNEL) is None
    assert st.catchup_watermark(CHANNEL) == catchup_mod._micro(ts(NOW - 60))
    eng.run_pass()
    assert handle.decisions.count("queued") == 3
    assert st.catchup_watermark(CHANNEL) == int(round(NOW * 1e6))


def test_unhandled_decision_keeps_the_watermark(tmp_path):
    # A message admission could not queue YET is neither queued nor
    # deliberately ignored: the watermark must not pass it, or the next tick
    # never sees it. ("failed" moved INTO the settled set in r8: a row that
    # reached failed_requests is a durable terminal state, visible in
    # `status`; re-filing it every tick would grow the count for ever.)
    class Failing(HandleSpy):
        def __call__(self, event_key, event):
            super().__call__(event_key, event)
            return "retrying"  # the decision outside SETTLED_DECISIONS

    eng, st, poster, handle, audit = make_catchup(tmp_path, handle=Failing())
    poster.respect_window = True
    poster.history_pages = {CHANNEL: [[msg(ts(NOW - 60))]]}
    eng.run_pass()
    assert st.catchup_watermark(CHANNEL) == int(round((NOW - catchup_mod.FIRST_WINDOW_S) * 1e6))


def test_thread_walk_advances_only_its_reply_cursor(tmp_path):
    # r7-B: a completed thread walk advances the thread's own cursor — the
    # channel watermark is no longer coupled to replies — and the next pass
    # re-reads nothing.
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    st.remember_thread(CHANNEL, ts(NOW - 300), "loyalty-intake", now=NOW - 300)
    poster.replies_pages = {(CHANNEL, ts(NOW - 300)): [[msg(ts(NOW - 240), thread_ts=ts(NOW - 300))]]}
    eng.run_pass()
    assert st.thread_reply_cursor(CHANNEL, ts(NOW - 300)) == ts(NOW - 240)
    eng.run_pass()
    assert len(handle.calls) == 1


def test_capped_thread_walk_progresses_each_reply_once(tmp_path):
    # r7-B: replies come oldest first, so a walk stopped by the page cap has
    # still advanced the cursor past every fully filed page; the next pass
    # continues from it and every reply is handled exactly once.
    class PagedRepliesPoster:
        """Slack-shaped replies: the window applies server-side, pages run
        OLDEST first (conversations.replies returns the earliest messages
        of the time range first, then pages by next_cursor)."""

        def __init__(self, messages, page_size=2):
            self.messages = sorted(messages, key=lambda m: catchup_mod._micro(m["ts"]))
            self.page_size = page_size
            self.windows = []

        def history(self, channel, oldest, latest, limit, cursor=None):
            return [], None

        def replies(self, channel, thread_ts, limit, cursor=None, oldest=None, latest=None):
            self.windows.append((channel, thread_ts, oldest, latest))
            lo, hi = catchup_mod._micro(oldest), catchup_mod._micro(latest)
            window = [m for m in self.messages
                      if lo is not None and hi is not None
                      and lo < (catchup_mod._micro(m["ts"]) or lo) <= hi]
            start = int(cursor or 0)
            page = window[start:start + self.page_size]
            following = start + self.page_size
            return page, (str(following) if following < len(window) else None)

    root = ts(NOW - 300)
    replies = [msg(ts(NOW - 240 + 10 * index), thread_ts=root, text=f"ответ {index}")
               for index in range(12)]
    poster = PagedRepliesPoster(replies, page_size=2)  # 6 pages under a cap of 5
    eng, st, _poster, handle, audit = make_catchup(tmp_path, poster=poster, handle=DedupHandleSpy())
    st.remember_thread(CHANNEL, root, "loyalty-intake", now=NOW - 300, trigger_ts=root)
    original = catchup_mod.MAX_PAGES
    catchup_mod.MAX_PAGES = 5
    try:
        eng.run_pass()
        # Then the capped pass filed five pages and the cursor sits on the
        # newest message of the fifth.
        assert handle.decisions.count("queued") == 10
        assert st.thread_reply_cursor(CHANNEL, root) == replies[9]["ts"]
        eng.run_pass()
    finally:
        catchup_mod.MAX_PAGES = original
    # Then the remaining replies were handled and nothing was re-queued.
    assert handle.decisions.count("queued") == 12
    assert sorted(event["ts"] for _key, event in handle.calls) == sorted(r["ts"] for r in replies)
    assert st.thread_reply_cursor(CHANNEL, root) == replies[-1]["ts"]
    eng.run_pass()
    assert handle.decisions.count("queued") == 12


def test_timer_runs_first_pass_then_interval_and_stops_cleanly(tmp_path):
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    eng._interval_s = 0.05
    poster.history_pages = {CHANNEL: [[msg(ts(NOW - 60))]]}
    eng.start()

    def passes() -> int:
        return sum(1 for kind, _ in audit.records if kind == "catchup")

    deadline = time.monotonic() + 5.0
    while passes() < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert passes() >= 3, "the first pass must run right after start, then more"
    # The same message cannot re-queue: every later pass finds nothing.
    assert len(handle.calls) == 1
    eng.stop()
    stopped_at = passes()
    time.sleep(0.15)
    assert passes() == stopped_at  # no pass after stop()


def test_dm_threads_get_the_im_channel_type(tmp_path):
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    st.remember_thread("D1234567890", ts(NOW - 300), "general", now=NOW - 300)
    poster.replies_pages = {("D1234567890", ts(NOW - 300)): [[msg(ts(NOW - 240))]]}
    eng.run_pass()
    assert handle.calls[0][1]["channel_type"] == "im"


# --- r4 finding 1: a capped walk must make progress --------------------------


class PagedHistoryPoster:
    """Slack-shaped history: the ts window is applied first, then paging.

    Real conversations.history filters by the window on the server and pages
    the result newest first; the old fake paged first, which cannot show a
    resume walk that narrows its window.
    """

    def __init__(self, messages, page_size=2):
        self.messages = sorted(messages, key=lambda message: catchup_mod._micro(message["ts"]), reverse=True)
        self.page_size = page_size
        self.calls = []
        self.replies_calls = []

    def history(self, channel, oldest, latest, limit, cursor=None):
        self.calls.append((channel, oldest, latest))
        lo, hi = catchup_mod._micro(oldest), catchup_mod._micro(latest)
        window = [message for message in self.messages
                  if lo is not None and hi is not None
                  and lo < catchup_mod._micro(message["ts"]) <= hi]
        start = int(cursor or 0)
        page = window[start:start + self.page_size]
        following = start + self.page_size
        return page, (str(following) if following < len(window) else None)

    def replies(self, channel, thread_ts, limit, cursor=None, oldest=None, latest=None):
        self.replies_calls.append((channel, thread_ts))
        return [], None


def _with_cap(pages, size, action):
    original = catchup_mod.MAX_PAGES, catchup_mod.PAGE_SIZE
    catchup_mod.MAX_PAGES, catchup_mod.PAGE_SIZE = pages, size
    try:
        return action()
    finally:
        catchup_mod.MAX_PAGES, catchup_mod.PAGE_SIZE = original


def test_capped_walk_makes_progress_and_ends_at_the_newest(tmp_path):
    # P1: 2.5 page caps worth of missed messages. Before the fix every pass
    # re-read the same newest page, so the messages behind the cap were never
    # read and the watermark never moved.
    messages = [msg(ts(NOW - 10 * (index + 1))) for index in range(10)]
    poster = PagedHistoryPoster(messages, page_size=2)  # cap = 2 pages = 4 messages
    eng, st, poster, handle, audit = make_catchup(tmp_path, poster=poster, handle=DedupHandleSpy())

    def passes():
        for _ in range(3):
            eng.run_pass()

    _with_cap(2, 2, passes)
    # Then every missed message was handled exactly once and the watermark
    # landed on the newest one (not on "now": the follow-up pass does that).
    handled = [event["ts"] for _key, event in handle.calls]
    assert sorted(handled) == sorted(message["ts"] for message in messages)
    assert handle.decisions.count("queued") == 10
    assert st.catchup_watermark(CHANNEL) == catchup_mod._micro(messages[0]["ts"])
    assert st.catchup_resume(CHANNEL) is None
    # When one more pass runs, nothing is re-answered and the watermark is now.
    eng.run_pass()
    assert handle.decisions.count("queued") == 10
    assert st.catchup_watermark(CHANNEL) == int(round(NOW * 1e6))


def test_interrupted_resume_survives_a_restart(tmp_path):
    # P1: the resume point lives in state.db, so a listener restarted in the
    # middle of a long history keeps walking down instead of starting over.
    messages = [msg(ts(NOW - 10 * (index + 1))) for index in range(6)]
    poster = PagedHistoryPoster(messages, page_size=2)
    eng, st, poster, handle, audit = make_catchup(tmp_path, poster=poster, handle=DedupHandleSpy())

    _with_cap(1, 2, eng.run_pass)  # one page only: 2 of 6 messages
    assert len(handle.calls) == 2
    resume = st.catchup_resume(CHANNEL)
    assert resume is not None and resume[0] == catchup_mod._micro(messages[1]["ts"])

    # Given the listener restarts with the same state.db
    reopened = store_mod.Store(tmp_path / "state.db")
    restarted = catchup_mod.CatchUp(
        store=reopened, audit=AuditSpy(), poster=poster, routes=ROUTES,
        handle=handle, bot_user=BOT, now=lambda: NOW,
    )
    # When the capped passes continue after the restart
    _with_cap(1, 2, lambda: [restarted.run_pass(), restarted.run_pass()])
    # Then nothing was lost and nothing was answered twice.
    handled = [event["ts"] for _key, event in handle.calls]
    assert sorted(handled) == sorted(message["ts"] for message in messages)
    assert handle.decisions.count("queued") == 6
    assert reopened.catchup_watermark(CHANNEL) == catchup_mod._micro(messages[0]["ts"])
    assert reopened.catchup_resume(CHANNEL) is None


def test_short_page_with_a_cursor_still_saves_the_resume_point(tmp_path):
    # P1 (r5-A): Slack may return fewer than `limit` messages on a page
    # that still carries a next cursor. Deciding progress by the page
    # length missed the resume point, so every pass re-read the same short
    # page and the messages behind it were never reached.
    messages = [msg(ts(NOW - 10 * (index + 1))) for index in range(4)]
    poster = PagedHistoryPoster(messages, page_size=1)  # short pages, cursor present
    eng, st, poster, handle, audit = make_catchup(tmp_path, poster=poster, handle=DedupHandleSpy())

    _with_cap(2, 2, lambda: [eng.run_pass() for _ in range(4)])

    # Then every message was reached exactly once and the walk finished.
    handled = [event["ts"] for _key, event in handle.calls]
    assert sorted(handled) == sorted(message["ts"] for message in messages)
    assert handle.decisions.count("queued") == 4
    assert st.catchup_resume(CHANNEL) is None
    # And a following pass moves the watermark to now, finding nothing new.
    eng.run_pass()
    assert handle.decisions.count("queued") == 4
    assert st.catchup_watermark(CHANNEL) == int(round(NOW * 1e6))


# --- r4 finding 3: one bad thread must not drop the channel history ---------


def test_gone_thread_is_forgotten_and_the_history_still_advances(tmp_path):
    # P1: a thread Slack no longer has must be forgotten and settled, not
    # retried for ever and not allowed to abort the whole channel pass.
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    st.remember_thread(CHANNEL, ts(NOW - 300), "loyalty-intake", now=NOW - 300)
    poster.history_pages = {CHANNEL: [[msg(ts(NOW - 60))]]}
    poster.replies_error = SlackError(code="thread_not_found")

    lines = eng.run_pass()

    # Then the already fetched history batch was handled and the thread is gone.
    assert lines[0]["found"] == 1 and lines[0]["queued"] == 1
    assert st.known_thread(CHANNEL, ts(NOW - 300)) is False
    assert st.catchup_watermark(CHANNEL) == int(round(NOW * 1e6))
    assert any(kind == "catchup-thread-gone" for kind, _ in audit.records)


def test_gone_thread_is_classified_through_the_real_adapter(tmp_path):
    # P1 (r5-A): the classification needs the Slack error CODE carried by
    # the adapter. The web client here raises a slack_sdk-shaped API error
    # with error=thread_not_found; the adapter's bare SlackError() hid it,
    # so the deleted thread was retried for ever instead of forgotten.
    from tests.test_hh_slack_ops import FakeApiError
    from tools.hh import slack_ops

    class ApiErrorWeb:
        """A web fake whose conversations.replies always fails with an API error."""

        def __init__(self, code, history_page):
            self.code = code
            self.history_page = history_page

        def conversations_history(self, *, channel, oldest, latest, limit,
                                  cursor=None, inclusive=None):
            return {"messages": self.history_page}

        def conversations_replies(self, *, channel, ts, limit, cursor=None,
                                  oldest=None, latest=None, inclusive=None):
            raise FakeApiError(self.code)

    st = store_mod.Store(tmp_path / "state.db")
    st.remember_thread(CHANNEL, ts(NOW - 300), "loyalty-intake", now=NOW - 300)
    ops = slack_ops.Slack(ApiErrorWeb("thread_not_found", [msg(ts(NOW - 60))]))
    eng = catchup_mod.CatchUp(store=st, audit=AuditSpy(), poster=ops, routes=ROUTES,
                              handle=HandleSpy(), bot_user=BOT, now=lambda: NOW)
    lines = eng.run_pass()
    # Then the thread is gone for good and the history was still handled.
    assert st.known_thread(CHANNEL, ts(NOW - 300)) is False
    assert lines[0]["found"] == 1 and lines[0]["queued"] == 1
    assert st.catchup_watermark(CHANNEL) == int(round(NOW * 1e6))


def test_thread_read_error_keeps_the_cursor_and_lets_the_watermark_go(tmp_path):
    # P1 (r7-B): any other Slack failure is transient: the thread is kept
    # and its cursor stays, so the next tick retries from it. The channel
    # watermark no longer waits for threads — replies are behind the
    # thread's own cursor, not behind the watermark — and the already
    # fetched history is still handled.
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    st.remember_thread(CHANNEL, ts(NOW - 300), "loyalty-intake", now=NOW - 300)
    poster.history_pages = {CHANNEL: [[msg(ts(NOW - 60))]]}
    poster.replies_error = SlackError(code="ratelimited")

    lines = eng.run_pass()

    assert lines[0]["found"] == 1 and lines[0]["queued"] == 1
    assert st.known_thread(CHANNEL, ts(NOW - 300)) is True
    assert st.thread_reply_cursor(CHANNEL, ts(NOW - 300)) == ts(NOW - 300)
    assert st.catchup_watermark(CHANNEL) == int(round(NOW * 1e6))
    assert any(kind == "catchup-thread-error" for kind, _ in audit.records)
    # The audit names the exception type only, never a message.
    assert "ratelimited" not in str(audit.records)


def test_one_bad_thread_does_not_stop_the_other_threads(tmp_path):
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    st.remember_thread(CHANNEL, ts(NOW - 300), "loyalty-intake", now=NOW - 300)
    st.remember_thread(CHANNEL, ts(NOW - 200), "loyalty-intake", now=NOW - 200)
    poster.replies_pages = {
        (CHANNEL, ts(NOW - 200)): [[msg(ts(NOW - 150), thread_ts=ts(NOW - 200))]],
    }
    original = poster.replies

    def only_first_thread_fails(channel, thread_ts, limit, cursor=None, oldest=None, latest=None):
        if thread_ts == ts(NOW - 300):
            raise SlackError(code="fatal_error")
        return original(channel, thread_ts, limit, cursor, oldest, latest)

    poster.replies = only_first_thread_fails
    lines = eng.run_pass()
    # Then the healthy thread's missed reply was still handled.
    assert lines[0]["found"] == 1 and lines[0]["queued"] == 1
    assert handle.calls[0][1]["thread_ts"] == ts(NOW - 200)


# --- r4 finding 4: drain the queue after a restart --------------------------


def test_queued_rows_are_drained_on_start_without_a_new_message(tmp_path):
    from tools.hh import turns
    from tests.test_hh_turns import FakeClaude, FakePoster as TurnPoster

    st = store_mod.Store(tmp_path / "state.db")
    turn_poster = TurnPoster()
    runner = turns.TurnRunner(
        store=st, audit=AuditSpy(), poster=turn_poster, state_dir=tmp_path,
        claude=FakeClaude(), replies=lambda *args, **kwargs: [],
        now=lambda: 1000.0, day=lambda: "2026-11-21", bot_user=BOT,
        socket_path=str(tmp_path / "hh-say.sock"),
    )
    st.enqueue("general", {
        "event_id": "E-RESTART", "channel": "C1", "thread_ts": "1.0", "user": "U1",
        "ts": "10.0", "text": "вопрос после перезапуска", "profile": "general",
        "authority": "report", "ack_ts": "1.1",
    })
    from tests.test_hh_listener import make_listener
    worker, *_ = make_listener(tmp_path, runner=runner.run_pending)
    worker.start_processor()
    try:
        deadline = time.monotonic() + 3
        while not turn_poster.updates and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        worker.stop_processor()
    assert st.queue_length("general") == 0
    # r9 #832: the drained turn ended without hh-say — silence, but the
    # queue is empty (the request was processed, not lost).
    assert turn_poster.updates == [] and turn_poster.posts == []


def test_pre_migration_thread_reads_only_replies_after_the_migration(tmp_path):
    # r7-B: a thread row recorded before reply_cursor existed is migrated
    # with the migration moment as its cursor: replies older than the
    # migration were covered (or knowingly skipped) by the old window scan
    # and never become requests.
    import sqlite3

    path = tmp_path / "old-threads.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE threads (channel TEXT NOT NULL, thread_ts TEXT NOT NULL, "
               "profile TEXT, served_at REAL, PRIMARY KEY (channel, thread_ts))")
    db.execute(f"INSERT INTO threads VALUES ('{CHANNEL}', '{ts(NOW - 300)}', 'loyalty-intake', {NOW - 300})")
    db.commit()
    db.close()
    st = store_mod.Store(path, now=NOW - 200)  # the migration moment
    assert st.thread_reply_cursor(CHANNEL, ts(NOW - 300)) == ts(NOW - 200)
    poster = FakeHistoryPoster()
    handle = HandleSpy()
    poster.replies_pages = {(CHANNEL, ts(NOW - 300)): [[
        msg(ts(NOW - 350), thread_ts=ts(NOW - 300), text="до миграции"),
        msg(ts(NOW - 100), thread_ts=ts(NOW - 300), text="после миграции"),
    ]]}
    eng = catchup_mod.CatchUp(store=st, audit=AuditSpy(), poster=poster, routes=ROUTES,
                              handle=handle, bot_user=BOT, now=lambda: NOW)
    eng.run_pass()
    handled = [key for key, _event in handle.calls]
    assert handled == [f"catchup:{CHANNEL}:{ts(NOW - 100)}"]


# --- r8 review: the cursor never advances past undecided work ---------------


def test_an_unsetted_page_stops_the_walk_before_a_later_page_advances(tmp_path):
    # Review r8.1: page 1 holds a reply whose decision is not settled (its
    # row sits pending in the inbox), page 2 holds only the bot's newer
    # message. The walk must STOP: advancing through page 2 would move the
    # cursor past page 1's undecided reply, and the live admission would
    # then drop it as older than the trigger.
    eng, st, poster, handle, audit = make_catchup(tmp_path)
    root = ts(NOW - 600)
    trigger = ts(NOW - 100)
    st.remember_thread(CHANNEL, root, "loyalty-intake", now=NOW - 50, trigger_ts=trigger)
    undecided = msg(ts(NOW - 40), thread_ts=root, text="ждёт своего решения")
    bot_reply = msg(ts(NOW - 30), thread_ts=root, user=BOT, text="ответ бота")
    poster.replies_pages = {(CHANNEL, root): [[undecided], [bot_reply]]}

    class RetryingForUndecided:
        def __init__(self):
            self.calls = 0

        def __call__(self, event_key, event):
            self.calls += 1
            return "retrying" if event["text"] == undecided["text"] else "queued"

    handle = RetryingForUndecided()
    eng.handle = handle
    eng.run_pass()
    # Then the cursor never moved past the undecided reply: the walk stopped
    # at its page instead of advancing through the settled one behind it.
    assert handle.calls == 1  # page 2 was never fetched
    assert st.thread_reply_cursor(CHANNEL, root) == trigger


def test_an_exhausted_row_is_terminal_for_the_catchup_walk(tmp_path):
    # Review r8.2: a reply whose admission keeps failing lands in
    # failed_requests on its third attempt - a contract end-state. The walk
    # treats it as settled and advances the cursor, instead of re-filing the
    # same message every tick and growing failed_requests for ever.
    eng_listener, st, poster_l, runner, _spy = _make_listener(tmp_path)
    root = ts(NOW - 600)
    trigger = ts(NOW - 100)
    st.remember_thread(CHANNEL, root, "loyalty-intake", now=NOW - 50, trigger_ts=trigger)
    real_match = commands.match_service
    broken_for = {"отравленный вопрос"}

    def flaky_match(text, *_args, **_kwargs):
        if any(word in text for word in broken_for):
            raise RuntimeError("admission keeps failing")
        return real_match(text)

    commands.match_service = flaky_match
    try:
        poster = FakeHistoryPoster()
        poison = msg(ts(NOW - 40), thread_ts=root, user="USTAFF77", text="отравленный вопрос")
        poster.replies_pages = {(CHANNEL, root): [[poison]]}
        eng = catchup_mod.CatchUp(
            store=st, audit=AuditSpy(), poster=poster, routes=ROUTES,
            handle=eng_listener.handle_envelope, bot_user=BOT, now=lambda: NOW,
        )
        # The catch-up files and attempts once per pass; the inbox worker
        # (its retry poll) drives the remaining attempts between passes.
        for _pass in range(7):
            eng.run_pass()
            eng_listener.process_one()
    finally:
        commands.match_service = real_match
    assert st.failed_request_count("loyalty-intake") == 1  # recorded once, not per tick
    assert st.thread_reply_cursor(CHANNEL, root) == ts(NOW - 40)  # the cursor passed it
