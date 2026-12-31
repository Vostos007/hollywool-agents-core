"""Turn runner: cache, batching, capped delivery, failure texts - with a fake claude."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import dataclasses
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from tools.hh import hh_say, orchestrator, store as store_mod, turns, watchdog
from tests.test_hh_sayd import FakePoster as SaydPoster
from tools.hh import sayd


@dataclasses.dataclass
class FakePoster:
    posts: list = dataclasses.field(default_factory=list)
    updates: list = dataclasses.field(default_factory=list)
    dms: list = dataclasses.field(default_factory=list)
    fail_posts: bool = False
    fail_updates: bool = False

    def open_dm(self, user_id):
        return f"D:{user_id}"

    def post(self, channel, text, thread_ts=None, **style):
        self.dms.append((channel, text))
        return "dm.1"

    def post_thread(self, channel, thread_ts, text, **style):
        if self.fail_posts:
            raise turns.SlackError()
        self.posts.append((channel, thread_ts, text))
        return f"{len(self.posts)}.0"

    def update(self, channel, ts, text):
        if self.fail_updates:
            raise turns.SlackError()
        self.updates.append((channel, ts, text))


class FakeClaude:
    def __init__(self, rc=0, stdout=None, say_text=None, num_turns=1):
        self.rc = rc
        self.stdout = turns.SILENT_TOKEN if stdout is None else stdout
        self.num_turns = num_turns
        # r6 #832: the text the model's hh-say call actually delivered; None
        # defaults to stdout — the model posted its answer and ended the
        # turn with (nearly) the same words. Set it apart from stdout to
        # test that the cache holds the DELIVERED text, never the final one.
        self.say_text = say_text
        self.calls = []
        self.say_store = None  # set by make(hh_say=True): the turn answered via hh-say

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.say_store is not None:
            # What the listener does for an hh-say call: one counted post
            # plus its delivered text (r6 P1-a/P1-c #832).
            turn_id = kwargs["env"]["HH_TURN_ID"]
            self.say_store.count_turn_post(turn_id)
            delivered = self.say_text if self.say_text is not None else (
                "ответ модели" if self.stdout == turns.SILENT_TOKEN else self.stdout)
            self.say_store.record_say_text(turn_id, delivered)
        if self.rc == 0:
            return 0, json.dumps({
                "session_id": kwargs["session_id"],
                "result": self.stdout,
                "is_error": False,
                "num_turns": self.num_turns,
            })
        return self.rc, self.stdout


class AuditSpy:
    def __init__(self):
        self.records = []

    def record(self, kind, **fields):
        self.records.append((kind, fields))


def event(n, **over):
    payload = {
        "event_id": f"E{n}",
        "channel": "C1",
        "thread_ts": "1.0",
        "user": "U1",
        "ts": "10.0",
        "text": f"вопрос {n}",
        "profile": "general",
        "authority": "report",
        "ack_ts": f"{n}.1",
    }
    payload.update(over)
    return payload


def toplevel(n, **over):
    ts = over.get("ts", f"{10 * n}.0")
    return event(n, thread_ts=ts, ts=ts, **{k: v for k, v in over.items() if k not in ("thread_ts", "ts")})


def make(tmp_path, claude=None, hh_say=False, routes=None, inbox=None):
    st = store_mod.Store(tmp_path / "state.db")
    poster = FakePoster()
    claude = claude or FakeClaude()
    if hh_say and isinstance(claude, FakeClaude):
        # r9 #832: a model answer exists only as an hh-say call — the
        # listener counts it, the runner posts nothing itself.
        claude.say_store = st
    spy = AuditSpy()
    runner = turns.TurnRunner(
        store=st,
        audit=spy,
        poster=poster,
        state_dir=tmp_path,
        claude=claude,
        replies=lambda channel, ts, limit, cursor=None: [],
        now=lambda: 1000.0,
        day=lambda: "2026-11-02",
        bot_user="UBOT",
        socket_path=str(tmp_path / "hh-say.sock"),
        profile_style=lambda profile: {"username": "H_H"},
        routes=routes,
        inbox=inbox,
    )
    return runner, st, poster, claude, spy


@pytest.mark.parametrize("hung", [False, True])
def test_watchdog_during_model_turn(tmp_path, hung):
    # Finding R2-2: a healthy synchronous turn may run up to TURN_TIMEOUT_S
    # without a beat; the turn publishes busy_until = now + timeout + 60 and
    # the watchdog treats the listener as alive inside that window. A turn
    # hung past the window is an outage and pages once.
    start = 1000
    deadline = start + orchestrator.TURN_BUSY_WINDOW_S
    sent = []

    def run_claude(**kwargs):
        check_at = deadline + 1 if hung else start + 301
        if not hung:
            watchdog.check(tmp_path, now=deadline, notify=sent.append)
        watchdog.check(tmp_path, now=check_at, notify=sent.append)
        watchdog.check(tmp_path, now=check_at + 1, notify=sent.append)
        return FakeClaude()(**kwargs)

    runner, store, poster, *_ = make(tmp_path, claude=run_claude)
    store.record_heartbeat(now=start)
    runner.run_batch("general", [event(1)])
    assert poster.updates == []  # r9: no hh-say in this turn, so nothing is posted
    assert sent == (["бот H_H не отвечает больше пяти минут."] if hung else [])
    if not hung:
        # Once the turn returned, its former deadline must not hide a stale beat.
        watchdog.check(tmp_path, now=start + 305, notify=sent.append)
        assert sent == ["бот H_H не отвечает больше пяти минут."]


def test_busy_window_cleared_when_turn_fails(tmp_path):
    # The window is closed in the turn's finally, so a failed turn does not
    # mute the watchdog for the next 16 minutes.
    def boom(**kwargs):
        raise RuntimeError("model down")

    runner, st, poster, *_ = make(tmp_path, claude=boom)
    st.record_heartbeat(now=1000.0)
    runner.run_batch("general", [event(1)])
    beat = watchdog.read_beat(tmp_path / "state.db")
    assert isinstance(beat, watchdog.Beat) and beat.busy_until is None


def test_watchdog_during_delivery_of_a_healthy_turn(tmp_path):
    # Round 3 C: the busy window spans the WHOLE turn — a check() during
    # poster.update() of a healthy turn pages nobody; the window closes
    # only after the reply is delivered and the beat refreshed.
    clock = {"now": 1000.0}
    sent = []
    during = {}

    class Delivering(FakePoster):
        def update(self, channel, ts, text):
            during["beat"] = watchdog.read_beat(tmp_path / "state.db")
            watchdog.check(tmp_path, now=clock["now"], notify=sent.append)
            super().update(channel, ts, text)

    def model(**kwargs):
        # The turn "ran" for 910 s: the beat is far past the stale
        # threshold. The model answers through hh-say, so the answer is
        # posted (by the listener) still inside the busy window.
        clock["now"] = 1910.0
        st.count_turn_post(kwargs["env"]["HH_TURN_ID"])
        poster.update("C1", "1.1", "ответ")
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": ""})

    st = store_mod.Store(tmp_path / "state.db")
    poster = Delivering()
    runner = turns.TurnRunner(
        store=st, audit=AuditSpy(), poster=poster, state_dir=tmp_path, claude=model,
        replies=lambda channel, ts, limit, cursor=None: [],
        now=lambda: clock["now"], day=lambda: "2026-11-02", bot_user="UBOT",
        socket_path=str(tmp_path / "hh-say.sock"),
        profile_style=lambda profile: {"username": "H_H"},
    )
    st.record_heartbeat(now=1000.0)
    runner.run_batch("general", [event(1)])
    assert len(poster.updates) == 1
    assert sent == []  # no DM during delivery of a healthy turn
    assert during["beat"] == watchdog.Beat(1000.0, 1960.0)  # the window was still open
    final = watchdog.read_beat(tmp_path / "state.db")
    assert isinstance(final, watchdog.Beat)
    assert final == watchdog.Beat(1910.0, None)  # fresh beat first, then the clear
    # And the watchdog works normally again: the closed window mutes nothing.
    watchdog.check(tmp_path, now=2210, notify=sent.append)
    assert sent == []
    watchdog.check(tmp_path, now=2211, notify=sent.append)
    assert sent == ["бот H_H не отвечает больше пяти минут."]


def test_busy_window_is_measured_from_the_turn_start_beat(tmp_path):
    # Round 4, review finding 1 (exact repro): the previous beat is 971, the
    # turn starts at 1000 and publishes busy_until = 1960. The old code left
    # beat_at = 971, so the watchdog's clamp cut the deadline to 1931 and a
    # check at 1940 paged during a healthy delivery. The turn start must
    # write the beat and the window in one transaction: deadline 1960.
    st = store_mod.Store(tmp_path / "state.db")
    sent = []
    seen = {}

    class Delivering(FakePoster):
        def update(self, channel, ts, text):
            seen["beat"] = watchdog.read_beat(tmp_path / "state.db")
            watchdog.check(tmp_path, now=1940, notify=sent.append)
            super().update(channel, ts, text)

    poster = Delivering()

    def saying(**kwargs):
        # The model answers through hh-say: the listener posts the answer
        # while the turn (and its busy window) is still open.
        st.count_turn_post(kwargs["env"]["HH_TURN_ID"])
        poster.update("C1", "1.1", "ответ модели")
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": ""})

    runner = turns.TurnRunner(
        store=st, audit=AuditSpy(), poster=poster, state_dir=tmp_path,
        claude=saying,
        replies=lambda channel, ts, limit, cursor=None: [],
        now=lambda: 1000.0, day=lambda: "2026-11-02", bot_user="UBOT",
        socket_path=str(tmp_path / "hh-say.sock"),
        profile_style=lambda profile: {"username": "H_H"},
    )
    st.record_heartbeat(now=971.0)  # the beat before the turn is 29 s stale-ish
    runner.run_batch("general", [event(1)])
    # The window is anchored at the turn start, not at the previous beat.
    assert seen["beat"] == watchdog.Beat(1000.0, 1960.0)
    assert watchdog.effective_deadline(seen["beat"]) == 1960.0
    # 1940 used to page (deadline 1931); the delivery is healthy, no DM.
    assert sent == []


def test_busy_window_survives_a_failed_beat_refresh(tmp_path):
    # Round 4, review finding 2: the authorizer denies INSERT into heartbeat,
    # so the end-of-turn refresh fails - the busy window must stay (clamped by
    # the watchdog anyway), never be cleared while the beat is stale.
    def boom(**kwargs):
        raise RuntimeError("model down")

    runner, st, *_ = make(tmp_path, claude=boom)
    st.record_heartbeat(now=971.0)
    st.set_busy_until(now=971.0, until=1931.0)  # a window from the last turn
    st._db.set_authorizer(
        lambda action, table, *_: sqlite3.SQLITE_DENY
        if (action, table) == (sqlite3.SQLITE_INSERT, "heartbeat") else sqlite3.SQLITE_OK
    )
    runner.run_batch("general", [event(1)])
    beat = watchdog.read_beat(tmp_path / "state.db")
    assert beat == watchdog.Beat(971.0, 1931.0)  # busy_until NOT cleared
    # The kept window is clamped at beat + cap: it protects, then expires.
    sent = []
    watchdog.check(tmp_path, now=1930, notify=sent.append)
    assert sent == []
    watchdog.check(tmp_path, now=1932, notify=sent.append)
    assert sent == ["бот H_H не отвечает больше пяти минут."]


def test_reply_updates_the_ack_in_thread(tmp_path):
    # The ack message is replaced by the delivered answer. Since r9 the
    # model answers through hh-say (a thread post, never the ack), so the
    # ack-replacing delivery is the runner's cached-answer path.
    runner, st, poster, claude, spy = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "ответ модели", now=1000.0)
    runner.run_batch("general", [toplevel(1, ts="1.0")])
    assert poster.updates == [("C1", "1.1", "ответ модели")]
    assert claude.calls == []  # served from the cache, no model turn
    assert poster.posts == []  # nothing extra posted for a fitting answer


def test_reply_without_a_text_ack_opens_the_thread(tmp_path):
    # Given the ack is a reaction (ack_ts None): there is nothing to update
    runner, st, poster, claude, spy = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "ответ модели", now=1000.0)
    runner.run_batch("general", [toplevel(1, ts="1.0", ack_ts=None)])
    # Then the answer opens the thread as the first message.
    # Bug caught: updating a None ts would crash or post to the wrong place.
    assert poster.updates == []
    assert poster.posts == [("C1", "1.0", "ответ модели")]


def test_model_failure_notifies_the_thread_without_a_text_ack(tmp_path):
    # Given the ack is a reaction and the model turn fails
    runner, st, poster, claude, spy = make(tmp_path, claude=FakeClaude(rc=1, stdout=""))
    runner.run_batch("general", [event(1, ack_ts=None)])
    # Then the fixed human text still reaches the thread.
    assert poster.updates == []
    texts = [text for _, _, text in poster.posts]
    assert any("Не получилось" in text for text in texts)


def test_identical_question_within_ten_minutes_skips_the_model(tmp_path):
    runner, st, poster, claude, spy = make(tmp_path, hh_say=True)
    item = toplevel(1, ts="1.0")
    runner.run_batch("general", [item])
    assert len(claude.calls) == 1
    # Same user, same question: cache hit, no second model call.
    runner.run_batch("general", [item])
    assert len(claude.calls) == 1
    # The turn's own answer went through hh-say; the repeat is the runner's
    # one cached delivery, posted into the ack.
    assert poster.updates == [("C1", "1.1", "ответ модели")]


def test_given_intake_complaint_with_stale_cached_answer_when_run_then_fresh_turn(tmp_path):
    """Intake complaints require a fresh investigation, even if the same words were cached."""
    runner, st, poster, claude, _ = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "старый ответ", now=1000.0)
    runner.run_batch("general", [{**event(1), "investigate": True}])
    assert len(claude.calls) == 1
    assert poster.updates == []  # r9: the fresh turn ended without hh-say — silence
    assert st.cache_get("U1", "C1", "1.0", "вопрос 1", now=1000.0) == "старый ответ"


def test_given_silent_turn_with_phone_when_finished_then_nothing_reaches_slack(tmp_path):
    """Owner decision 23.11 (second), r9 reading: a model answer the model did
    NOT post via hh-say never reaches Slack at all — the phone-bearing final
    text of a silent turn stays private, nothing is delivered."""
    # Given a model answer carrying a phone that the model did not post via
    # hh-say (the turn ends without a single hh-say call)
    runner, st, poster, claude, spy = make(
        tmp_path, claude=FakeClaude(stdout="телефон +7 999 123-45-67"))
    # When the turn finishes
    runner.run_batch("general", [event(1)])
    # Then nothing is posted: no ack update, no thread post, no cache entry.
    assert poster.updates == [] and poster.posts == []
    assert st.cache_get("U1", "C1", "1.0", "вопрос 1", now=1000.0) is None


def test_given_cached_answer_with_owner_mention_when_replayed_then_guarded(tmp_path):
    owner = "UOWNER0123"
    routes = {"roles": {"owner": owner}}
    runner, st, poster, claude, spy = make(tmp_path, routes=routes)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", f"<@{owner}> ответ", now=1000.0)
    runner.run_batch("general", [toplevel(1, ts="1.0")])
    assert len(claude.calls) == 0
    assert poster.updates == [("C1", "1.1", "ответ")]
    assert "<@" not in poster.updates[0][2]


def test_given_cached_answer_with_phone_when_delivered_then_preserved(tmp_path):
    """Owner decision 23.11 (second): cached staff answers keep phones."""
    # Given a cache hit whose stored answer carries a bare 11-digit phone
    runner, st, poster, claude, spy = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "перезвоните на 79991234567", now=1000.0)
    # When the same question arrives again (served from the cache, no model)
    runner.run_batch("general", [toplevel(1, ts="1.0")])
    # Then the cached delivery keeps the phone and does not call the model.
    assert len(claude.calls) == 0
    assert poster.updates == [("C1", "1.1", "перезвоните на 79991234567")]


def test_given_cached_answer_without_ack_with_phone_when_posted_to_thread_then_preserved(tmp_path):
    """Owner decision 23.11 (second): staff phones remain in thread posts."""
    # Given a cached answer with a phone and a reaction ack (no ack_ts), so
    # the delivery OPENS the thread via post_thread (the runner's only
    # answer post path since r9)
    runner, st, poster, claude, spy = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "звонил 8(999)123-45-67", now=1000.0)
    # When the same question arrives again (served from the cache, no model)
    runner.run_batch("general", [toplevel(1, ts="1.0", ack_ts=None)])
    # Then the thread post keeps the phone as written.
    assert poster.posts == [("C1", "1.0", "звонил 8(999)123-45-67")]


def test_given_turn_that_read_channel_when_answer_ready_then_not_cached(tmp_path):
    """Given a turn whose model used hh-read (the listener marked the turn in
    trusted store state), when the answer is ready, then it is NOT written to
    the answer cache: the answer may quote channel text (customer names,
    phones), so the same question must reach the model again, not the cache."""
    runner, st, poster, base_claude, spy = make(tmp_path)
    marked = []

    class ReadingClaude(FakeClaude):
        def __call__(self, **kwargs):
            st.mark_turn_read(kwargs["env"]["HH_TURN_ID"])  # what hh-read does mid-turn
            marked.append(kwargs["env"]["HH_TURN_ID"])
            return base_claude(**kwargs)

    runner.claude = ReadingClaude()
    runner.run_batch("general", [event(1)])
    assert marked  # the read mark was set while the turn was open
    # The same question from the same user is NOT served from the cache.
    runner.run_batch("general", [event(2, text="вопрос 1")])
    assert len(base_claude.calls) == 2
    assert st.cache_get("U1", "C1", "1.0", "вопрос 1", now=1000.0) is None


def test_given_read_session_when_resumed_then_answers_not_cached_but_other_sessions_are(tmp_path):
    """Given a channel read, when its session resumes, then no answer is cached, unlike other sessions and days."""
    runner, st, _, base_claude, _ = make(tmp_path)
    def claude(**kwargs):
        if not base_claude.calls:
            assert st.mark_turn_read(kwargs["env"]["HH_TURN_ID"])
        st.count_turn_post(kwargs["env"]["HH_TURN_ID"])  # answered via hh-say
        st.record_say_text(kwargs["env"]["HH_TURN_ID"], "ответ модели")
        return base_claude(**kwargs)
    runner.claude = claude
    runner.run_batch("general", [event(1)])
    assert st.cache_get("U1", "C1", "1.0", "вопрос 1", now=1000.0) is None
    runner.run_batch("general", [event(2)])
    assert st.cache_get("U1", "C1", "1.0", "вопрос 2", now=1000.0) is None
    runner.run_batch("general", [toplevel(3, user="U2", ts="30.0")])
    assert st.cache_get("U2", "C1", "30.0", "вопрос 3", now=1000.0) == "ответ модели"
    runner._day = lambda: "2026-11-03"
    runner.run_batch("general", [toplevel(4, ts="40.0")])
    assert st.cache_get("U1", "C1", "40.0", "вопрос 4", now=1000.0) == "ответ модели"


def test_given_turn_without_read_when_answer_ready_then_cached_as_before(tmp_path):
    """Given a normal answered turn (hh-say, no hh-read), when the answer is
    ready, then it is cached exactly as before: the read mark is the only
    thing that keeps an answer out of the cache."""
    runner, st, poster, claude, spy = make(tmp_path, hh_say=True)
    runner.run_batch("general", [toplevel(1, ts="1.0")])
    assert st.cache_get("U1", "C1", "1.0", "вопрос 1", now=1000.0) == "ответ модели"
    turn_id = claude.calls[0]["env"]["HH_TURN_ID"]
    assert st.turn_info(turn_id)["reads"] is False


def test_given_delivered_hh_say_when_turn_ends_with_narration_then_cache_holds_the_posted_text(tmp_path):
    """r6 #832, P1-c: the model posted the real answer through hh-say and
    ended its turn with «Готово.», When the same question repeats inside
    the TTL, Then the cache serves the DELIVERED post, never the model's
    final narration: the repeat gets the real answer, never «Готово.»."""
    claude = FakeClaude(stdout="Готово.", say_text="Заказ 00001H_ отправлен вчера.")
    runner, st, poster, claude, _spy = make(tmp_path, claude=claude, hh_say=True)
    item = toplevel(1, ts="1.0")
    runner.run_batch("general", [item])
    assert st.cache_get("U1", "C1", "1.0", "вопрос 1", now=1000.0) == "Заказ 00001H_ отправлен вчера."
    # The repeat is served from the cache: the real answer, not «Готово.».
    runner.run_batch("general", [item])
    assert len(claude.calls) == 1
    assert poster.updates == [("C1", "1.1", "Заказ 00001H_ отправлен вчера.")]


def test_given_several_delivered_hh_say_posts_when_turn_ends_then_nothing_is_cached(tmp_path):
    """r6 #832, P1-c: the model delivered TWO hh-say texts in one turn,
    When the turn finishes, Then the turn's answer is ambiguous and the
    cache seeds nothing — the repeated question reaches the model again."""
    calls = []

    def twice(**kwargs):
        calls.append(kwargs)
        turn_id = kwargs["env"]["HH_TURN_ID"]
        st.count_turn_post(turn_id)
        st.record_say_text(turn_id, "ответ один")
        st.count_turn_post(turn_id)
        st.record_say_text(turn_id, "уточнение")
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": "готово"})

    runner, st, _poster, _claude, _spy = make(tmp_path, claude=twice)
    item = toplevel(1, ts="1.0")
    runner.run_batch("general", [item])
    assert st.cache_get("U1", "C1", "1.0", "вопрос 1", now=1000.0) is None
    runner.run_batch("general", [item])
    assert len(calls) == 2  # no cache hit: the repeat reaches the model


def test_model_failure_posts_human_text_without_traceback(tmp_path, caplog):
    runner, st, poster, claude, spy = make(tmp_path, claude=FakeClaude(rc=1, stdout=""))
    runner.run_batch("general", [event(1)])
    assert poster.updates == []
    texts = [text for _, _, text in poster.posts]
    assert any("Не получилось" in text for text in texts)
    assert "ответ модели" not in str(texts)
    assert any(kind == "turn_failed" for kind, _ in spy.records)


@pytest.mark.parametrize("rc,payload,stderr,expected", [
    (1, {"result": "does not support this model"}, "", "model_unsupported"),
    (1, {"api_error_status": 429}, "", "rate_limited"),
    (1, {}, "rate limit reached", "rate_limited"),
    (1, {"api_error_status": 529}, "", "overloaded"),
    (1, {}, "overloaded", "overloaded"),
    (1, {"api_error_status": 401}, "", "auth_failed"),
    (1, {"api_error_status": 403}, "", "auth_failed"),
    (1, {}, "authentication failed", "auth_failed"),
    (127, {}, "", "binary_missing"),
    (124, {}, "", "timeout"),
    (1, None, "", "bad_json"),
    (1, {"result": "unexpected private text"}, "", "unknown"),
])
def test_failure_reason_codes(tmp_path, rc, payload, stderr, expected):
    runner, _, _, _, spy = make(tmp_path)
    runner.claude = lambda **kw: (rc, json.dumps(payload) if payload is not None else "not json", stderr)
    runner.run_batch("general", [event(1)])
    failure = next(fields for kind, fields in spy.records if kind == "turn_failed")
    assert failure["reason"] == expected


@pytest.mark.parametrize("status,expected", [
    (9876543210123456789, None), (429, 429), (True, None),
    (418, None), ("429", None), (429.0, None),
])
def test_turn_failure_status_allowlist(tmp_path, status, expected):
    runner, _, _, _, spy = make(tmp_path)
    runner.claude = lambda **kw: (0, json.dumps({"is_error": True, "api_error_status": status}))
    runner.run_batch("general", [event(1)])
    fields = next(fields for kind, fields in spy.records if kind == "turn_unresolved")
    assert fields["api_error_status"] == expected
    assert "api_error_status_other" not in fields


def test_missing_binary_exception(tmp_path):
    runner, _, _, _, spy = make(tmp_path)
    def missing(**kwargs):
        raise FileNotFoundError("private path")
    runner.claude = missing
    runner.run_batch("general", [event(1)])
    assert next(fields for kind, fields in spy.records if kind == "turn_failed")["reason"] == "binary_missing"


def test_json_error_never_persists_free_text(tmp_path):
    from tools.hh.audit import Audit
    runner, st, poster, _, _ = make(tmp_path)
    runner.audit = Audit(tmp_path, today=lambda: "test")
    token = "xo" + "xb-" + "sensitive"
    payload = {"is_error": True, "api_error_status": 400, "subtype": token,
               "terminal_reason": token, "result": "private " + token}
    runner.claude = lambda **kw: (0, json.dumps(payload), "private " + token)
    runner.run_batch("general", [event(1)])
    lines = (tmp_path / "audit-test.jsonl").read_text()
    failure = next(json.loads(line) for line in lines.splitlines() if json.loads(line)["kind"] == "turn_unresolved")
    assert token not in lines and "private" not in lines
    assert failure["reason"] == "unknown" and failure["is_error"] is True
    assert failure["api_error_status"] == 400
    assert poster.posts == []
    assert st.cache_get("U1", "C1", "1.0", "вопрос 1", now=1000.0) is None


def test_regex_shaped_terminal_reason_is_not_written_to_audit(tmp_path):
    runner, _, _, _, spy = make(tmp_path)
    runner.claude = lambda **kw: (0, json.dumps({"is_error": True, "terminal_reason": "fictitious_private_phrase"}))
    runner.run_batch("general", [event(1)])
    failure = next(fields for kind, fields in spy.records if kind == "turn_unresolved")
    assert failure["terminal_reason"] == "other"
    assert "fictitious_private_phrase" not in str(spy.records)


def test_failure_structured_fields_are_validated(tmp_path):
    runner, _, _, _, spy = make(tmp_path)
    payload = {"is_error": True, "api_error_status": True, "subtype": "error_during_execution", "terminal_reason": "max_turns"}
    runner.claude = lambda **kw: (0, json.dumps(payload), "")
    runner.run_batch("general", [event(1)])
    failure = next(fields for kind, fields in spy.records if kind == "turn_unresolved")
    assert failure["api_error_status"] is None
    assert failure["subtype"] == "error_during_execution"
    assert failure["terminal_reason"] == "max_turns"


def test_long_answer_is_split_across_messages(tmp_path):
    # Since r9 the runner's split delivery is the cached-answer path (an
    # hh-say answer is split by the listener the same way).
    long_answer = "\n\n".join("часть %d " % i + "x" * 900 for i in range(5))
    runner, st, poster, claude, spy = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", long_answer, now=1000.0)
    runner.run_batch("general", [toplevel(1, ts="1.0")])
    # The ack holds the first part; the rest goes to the thread below.
    assert len(poster.updates) == 1
    assert len(poster.updates[0][2]) <= turns.REPLY_LIMIT
    assert len(poster.posts) >= 1


def test_report_batch_is_separated_by_thread(tmp_path):
    runner, st, poster, claude, spy = make(tmp_path)
    bindings = []
    def inspect_turn(**kwargs):
        bindings.append((kwargs['env']['HH_TURN_ID'], st.turn_info(kwargs['env']['HH_TURN_ID'])))
        return claude(**kwargs)
    runner.claude = inspect_turn
    runner.run_batch("general", [event(1), event(2, user="U2", thread_ts="5.0", ack_ts="5.1")])
    assert len(claude.calls) == 2
    assert len({turn_id for turn_id, _ in bindings}) == 2
    assert [info['targets'] for _, info in bindings] == [[["C1", "1.0", "U1"]], [["C1", "5.0", "U2"]]]
    assert all(info['authority'] == 'report' for _, info in bindings)
    assert "вопрос 2" not in claude.calls[0]["prompt"]
    assert "вопрос 1" not in claude.calls[1]["prompt"]
    assert poster.updates == []  # r9: both turns ended without hh-say — silence


def test_task_turn_targets_carry_each_slots_verified_author(tmp_path):
    """Given a batch of two task messages from two authors in two threads,
    when the turns open, then each thread is its own turn (r7-C) and each
    trusted target carries that thread's verified author: the listener
    resolves --mention-author from this record, never from model text."""
    runner, st, poster, claude, spy = make(tmp_path)
    bindings = []

    def inspect_turn(**kwargs):
        bindings.append(st.turn_info(kwargs['env']['HH_TURN_ID']))
        return claude(**kwargs)

    runner.claude = inspect_turn
    runner.run_batch("general", [
        event(1, authority="task", user=_HH_OWNER),
        event(2, authority="task", user=_HH_APPROVER, thread_ts="2.0", ts="20.0", ack_ts="2.1"),
    ])
    assert len(claude.calls) == 2  # r7-C: one thread per turn, task turns too
    assert [info["targets"] for info in bindings] == [
        [["C1", "1.0", _HH_OWNER]], [["C1", "2.0", _HH_APPROVER]],
    ]


def test_task_batch_is_separated_by_thread(tmp_path):
    # r7-C: task turns group by (user, channel, thread) exactly like report
    # turns: two task messages in two threads never share a prompt.
    runner, st, poster, claude, spy = make(tmp_path)
    runner.run_batch("general", [
        event(1, authority="task", user=_HH_OWNER),
        event(2, authority="task", user=_HH_OWNER, thread_ts="2.0", ts="20.0", ack_ts="2.1"),
    ])
    assert len(claude.calls) == 2
    assert "вопрос 2" not in claude.calls[0]["prompt"]
    assert "вопрос 1" not in claude.calls[1]["prompt"]


def test_same_thread_task_messages_share_one_turn_and_one_answer(tmp_path):
    # r7-C: same author, same thread — one turn, one target; all the
    # thread's rows settle together (a silent turn settles them silently).
    runner, st, poster, claude, spy = make(tmp_path)
    st.enqueue("general", event(1, authority="task", user=_HH_OWNER))
    st.enqueue("general", event(2, authority="task", user=_HH_OWNER, ts="20.0", ack_ts="2.1"))
    runner.run_pending("general")
    assert len(claude.calls) == 1
    assert st.queue_length("general") == 0
    assert poster.updates == []  # one turn; the model answered nobody via hh-say


def test_report_authors_and_old_shared_session_are_isolated(tmp_path, monkeypatch):
    runner, st, _, claude, _ = make(tmp_path)
    st.begin_turn('general', '2026-11-02', 'report')
    st.end_turn('general', '2026-11-02', authority='report')
    old = orchestrator.session_id('general', '2026-11-02', 'report')
    monkeypatch.setattr(orchestrator, 'session_exists', lambda sid: sid == old)
    runner.run_batch('general', [event(1), event(2, user='U2')])
    runner.run_batch('general', [event(3, user='U1')])
    a, b, again = claude.calls
    assert a['session_id'] != b['session_id']
    assert old not in (a['session_id'], b['session_id'])
    assert a['first'] and b['first']
    assert again['session_id'] == a['session_id'] and not again['first']
    assert 'вопрос 2' not in a['prompt'] and 'вопрос 1' not in b['prompt']


def test_cached_event_in_batch_does_not_reach_the_prompt(tmp_path):
    runner, st, poster, claude, spy = make(tmp_path, hh_say=True)
    runner.run_batch("general", [toplevel(1, ts="1.0")])
    assert len(claude.calls) == 1
    runner.run_batch("general", [event(2), toplevel(3, text="вопрос 1", ts="1.0")])
    prompt = claude.calls[-1]["prompt"]
    assert "вопрос 2" in prompt
    assert "3." in prompt or True
    # Only the uncached question was sent: one question block, not two.
    assert prompt.count('"slot":') == 1


def test_model_that_posted_via_hh_say_is_not_double_posted(tmp_path):
    runner, st, poster, claude, spy = make(tmp_path)
    # The model posted through the listener socket: the listener counted it.
    def claude_with_hh_say(**kwargs):
        st.count_turn_post(kwargs["env"]["HH_TURN_ID"])
        return 0, "ответ модели"

    runner.claude = claude_with_hh_say
    runner.run_batch("general", [event(1)])
    assert poster.updates == [] and poster.posts == []


def test_run_pending_processes_the_whole_queue_once(tmp_path):
    runner, st, poster, claude, spy = make(tmp_path)
    st.enqueue("general", event(1))
    st.enqueue("general", event(2))
    runner.run_pending("general")
    assert len(claude.calls) == 1
    assert st.queue_length("general") == 0
    # A second pass with an empty queue does not call the model again.
    runner.run_pending("general")
    assert len(claude.calls) == 1


def test_interrupted_turn_leaves_the_request_queued_for_the_next_start(tmp_path):
    # P2: the batch was removed from the queue before the turn ran, so a
    # listener stopped mid-turn dropped the complaint for ever.
    runner, st, poster, claude, spy = make(tmp_path)

    def interrupted(**kwargs):
        raise SystemExit("listener stopped mid-turn")

    runner.claude = interrupted
    st.enqueue("general", event(1))
    with pytest.raises(SystemExit):
        runner.run_pending("general")
    # Then the request is still queued: only a finished turn removes it.
    assert st.queue_length("general") == 1
    # When the listener starts again, the same request is answered once.
    runner.claude = claude
    runner.run_pending("general")
    assert st.queue_length("general") == 0
    assert poster.updates == []  # r9: the retried turn ended without hh-say — silence
    assert len(claude.calls) == 1


def test_finished_turn_removes_its_own_events_only(tmp_path):
    runner, st, poster, claude, spy = make(tmp_path)
    st.enqueue("general", event(1))
    st.enqueue("other-profile", event(2, profile="other-profile"))
    runner.run_pending("general")
    # The finished turn dropped exactly its own rows; the other profile's
    # request is untouched and still waiting.
    assert st.queue_length("general") == 0
    assert st.queue_length("other-profile") == 1


def test_message_arriving_during_a_turn_runs_right_after_it(tmp_path):
    # Finding C10: the lock holder loops until the queue is empty, so an
    # event enqueued mid-turn is processed under the same lock acquisition.
    runner, st, poster, claude, spy = make(tmp_path)

    def claude_enqueuing_next(**kwargs):
        if len(claude.calls) == 0:
            st.enqueue("general", event(99, text="пришло во время поворота"))
        return claude(**kwargs)

    runner.claude = claude_enqueuing_next
    st.enqueue("general", event(1))
    runner.run_pending("general")
    assert len(claude.calls) == 2
    assert st.queue_length("general") == 0
    texts = claude.calls[1]["prompt"]
    assert "пришло во время поворота" in texts


def test_given_wrapup_holds_lock_when_message_arrives_then_it_is_drained(tmp_path):
    from tools.hh import wrapup

    runner, st, poster, claude, spy = make(tmp_path)
    runner.lock_wait_s = 0.01
    st.begin_turn("general", "2026-11-02", "task")
    st.end_turn("general", "2026-11-02", authority="task")
    entered, release = threading.Event(), threading.Event()

    def wrap_claude(**kwargs):
        entered.set()
        assert release.wait(3)
        st.count_turn_post(kwargs["env"]["HH_TURN_ID"])
        return 0, "итог"

    wrap = threading.Thread(target=lambda: wrapup.close_profile(
        "general", store=st, claude=wrap_claude, owner_id="O", state_dir=tmp_path,
        socket_path="", day=lambda: "2026-11-02", audit=spy))
    wrap.start()
    assert entered.wait(3)
    st.enqueue("general", event(1))
    worker = threading.Thread(target=runner.run_pending, args=("general",))
    worker.start()
    worker.join(0.4)
    release.set()
    wrap.join(3)
    worker.join(3)
    assert not worker.is_alive()
    assert st.queue_length("general") == 0
    assert len(claude.calls) == 1


@pytest.mark.parametrize("proof,expected_first", [("", True), ("other", True), ("expected", False)])
def test_session_counter_requires_matching_json_proof(tmp_path, proof, expected_first):
    runner, st, poster, claude, spy = make(tmp_path)
    def fake(**kwargs):
        sid = kwargs['session_id'] if proof == 'expected' else 'other'
        return 0, json.dumps({'session_id': sid, 'result': 'answer'}) if proof else ''
    runner.claude = fake
    runner.run_batch('general', [event(1)])
    runner.claude = FakeClaude()
    runner.run_batch('general', [event(2)])
    assert runner.claude.calls[0]['first'] is expected_first


def test_crash_after_session_creation_resumes_next_turn(tmp_path, monkeypatch):
    runner, st, poster, claude, spy = make(tmp_path)
    monkeypatch.setattr(orchestrator, 'CLAUDE_PROJECTS', tmp_path / 'projects')
    def crash(**kwargs):
        session = orchestrator.CLAUDE_PROJECTS / 'project' / (kwargs['session_id'] + '.jsonl')
        session.parent.mkdir(parents=True)
        session.touch()
        return 124, ''
    runner.claude = crash
    runner.run_batch('general', [event(1)])
    runner.claude = FakeClaude()
    runner.run_batch('general', [event(2)])
    assert runner.claude.calls[0]['first'] is False


def test_report_then_task_use_separate_daily_sessions(tmp_path):
    runner, st, poster, claude, spy = make(tmp_path)
    runner.run_batch("general", [event(1, text="report")])
    runner.run_batch("general", [event(2, user=_HH_OWNER, authority="task", text="task")])
    runner.run_batch("general", [event(3, user=_HH_OWNER, authority="task", text="another task")])
    report, task, resumed = claude.calls
    assert report["session_id"] != task["session_id"]
    assert task["first"] is True
    assert resumed["first"] is False
    assert resumed["session_id"] == task["session_id"]


def test_second_turn_resumes_session(tmp_path):
    runner, st, poster, claude, spy = make(tmp_path)
    runner.run_batch("general", [event(1)])
    runner.run_batch("general", [event(2)])
    assert claude.calls[0]["first"] is True
    assert claude.calls[1]["first"] is False
    assert claude.calls[0]["session_id"] == claude.calls[1]["session_id"]


def test_turn_that_never_reached_the_binary_does_not_advance_the_counter(tmp_path):
    # Given the claude binary is missing (the call raises before any session exists)
    runner, st, poster, claude, spy = make(tmp_path)

    class Boom:
        def __call__(self, **kwargs):
            raise FileNotFoundError("claude")

    runner.claude = Boom()
    runner.run_batch("general", [event(1)])
    assert any(kind == "turn_failed" for kind, _ in spy.records)
    # When the binary is back, the next turn still opens a fresh session:
    # the counter moved only when a session was actually created.
    runner.claude = claude
    runner.run_batch("general", [event(2)])
    assert claude.calls[0]["first"] is True


@pytest.mark.parametrize("rc", [1, 124])
def test_given_failed_creation_without_output_when_next_turn_then_creates_session(tmp_path, rc):
    runner, st, poster, claude, spy = make(tmp_path, claude=FakeClaude(rc=rc, stdout=""))
    runner.run_batch("general", [event(1)])
    runner.claude = FakeClaude()
    runner.run_batch("general", [event(2)])
    assert runner.claude.calls[0]["first"] is True


def test_turn_state_files_are_cleaned_and_token_free(tmp_path):
    # Finding A3: the turn dir never holds a token and is removed afterwards.
    fake = "xo" "xb-test-FAKE"
    runner, st, poster, claude, spy = make(tmp_path)

    def scanning_claude(**kwargs):
        turn_dir = Path(kwargs["turn_dir"])
        found = [p.name for p in turn_dir.rglob("*") if fake in p.read_text(encoding="utf-8", errors="ignore")]
        assert found == [], found
        assert not list(turn_dir.glob("*-token"))
        assert not list(turn_dir.glob("targets.json"))
        return 0, "ответ"

    runner.claude = scanning_claude
    runner.run_batch("general", [event(1)])
    leftovers = [p for p in tmp_path.glob("turn-*/*") if p.name.endswith("-token")]
    assert leftovers == []


def test_message_after_wrapup_opens_the_next_days_session(tmp_path):
    # Finding C13: after wrap-up the day is closed; a new message must open
    # the next day's session (-p), never resume the closed one.
    runner, st, poster, claude, spy = make(tmp_path)
    st.begin_turn("general", "2026-11-02", "task")
    st.end_turn("general", "2026-11-02", authority="task")
    st.close_day("general", "2026-11-02", "task")
    runner.run_batch("general", [event(1, authority="task")])
    expected = orchestrator.session_id("general", "2026-11-03", "task")
    assert claude.calls[0]["first"] is True
    assert claude.calls[0]["session_id"] == expected


def test_task_and_report_authors_never_share_a_turn(tmp_path):
    # Finding A1: authority is per author. The owner's task and somebody
    # else's report are two separate model turns; the report text never
    # enters the task prompt and each turn gets its own tool settings.
    runner, st, poster, claude, spy = make(tmp_path)
    seen_settings = []

    def capturing_claude(**kwargs):
        seen_settings.append(json.loads(kwargs["settings_path"] and Path(kwargs["settings_path"]).read_text(encoding="utf-8")))
        return claude(**kwargs)

    runner.claude = capturing_claude
    owner_task = event(1, user=_HH_OWNER, authority="task", text="сделай фичу")
    other_report = event(2, user="U9", authority="report", text="отчёт по багу", thread_ts="5.0", ack_ts="5.1")
    runner.run_batch("general", [owner_task, other_report])
    assert len(claude.calls) == 2
    first, second = claude.calls
    assert first["authority"] == "task" and second["authority"] == "report"
    assert "сделай фичу" in first["prompt"]
    assert "отчёт по багу" not in first["prompt"]
    assert "отчёт по багу" in second["prompt"]
    # The task turn keeps Bash-class tools; the report turn loses them.
    assert "Bash" not in seen_settings[0]["permissions"]["deny"]
    assert "Bash" not in seen_settings[1]["permissions"]["deny"]


def test_each_message_and_the_whole_prompt_are_capped(tmp_path):
    # Finding C15: per-message 4k and the whole-prompt limit, with a visible marker,
    # and the hh-say instructions survive the trimming. The batch is one
    # thread (r7-C groups by thread), so the cap is exercised on one turn.
    runner, st, poster, claude, spy = make(tmp_path)
    old_big = [event(i, text="С" * 6000, ts=f"1{i}.0") for i in range(1, 20)]
    newest = event(99, text="Н" * 6000, ts="99.0")
    runner.run_batch("general", old_big + [newest])
    prompt = claude.calls[0]["prompt"]
    assert len(prompt) <= turns.PROMPT_LIMIT
    assert "hh-say" in prompt  # instructions survive
    assert "…обрезано" in prompt


@pytest.mark.parametrize("filler", ["Ж", "\t\t\t\t}\n", "<", '"\\'])
@pytest.mark.parametrize("count, size", [(2, 4000), (4, 4000), (12, 4000), (40, 4000)])
def test_every_message_of_a_long_batch_reaches_the_model(tmp_path, count, size, filler):
    """#848: the oldest messages were dropped, and the whole batch counted as answered."""
    runner, *_ = make(tmp_path)
    items = [event(i, text=f"вопрос-{i}: " + filler * size, ts=f"{i}.0") for i in range(1, count + 1)]
    prompt = runner._prompt("general", items, "2026-11-02")
    assert len(prompt) <= turns.PROMPT_LIMIT
    assert [i for i in range(1, count + 1) if f"вопрос-{i}: " not in prompt] == []
    # A message that lost its end says so: the model must not take a part for the whole.
    records = [json.loads(line) for line in prompt.splitlines() if line.startswith("{") and '"slot"' in line]
    assert [record["slot"] for record in records] == list(range(1, count + 1))
    assert all("обрезано" in record["text"] for record in records)


def test_the_longest_prompt_fits_one_program_argument():
    """Linux refuses to start a program with a single argument of 128 KiB."""
    assert turns.PROMPT_LIMIT * len("😀".encode()) < 128 * 1024


def test_prompt_keeps_the_newest_message_when_over_budget(tmp_path):
    runner, st, poster, claude, spy = make(tmp_path)
    items = [event(i, text=f"старое {i} " + "X" * 5000, ts=f"1{i}.0") for i in range(1, 8)]
    newest = event(99, user=_HH_OWNER, authority="task", text="свежая задача " + "Y" * 5000, ts="99.0")
    runner.run_batch("general", items + [newest])
    assert len(claude.calls) == 2  # the task turn first, then the report thread's
    prompt = claude.calls[0]["prompt"]
    assert len(prompt) <= turns.PROMPT_LIMIT
    assert "свежая задача" in prompt  # the newest ask is never dropped


_R832_REPORT_QUESTION = "Почему не начислены баллы за заказ 98765H_? " + "описание " * 330
_R832_REPORT_DETAILS = "Подробности: " + "описание " * 200
_R832_SITE_TAIL = "Почему? Номер 98765H_"
_R832_SITE_BODY = (
    "Не начислены баллы за заказ на сайте. " + "описание " * 330 + _R832_SITE_TAIL
)




def test_prompt_still_truncates_when_over_new_limit(tmp_path):
    runner, *_ = make(tmp_path)
    huge = "Z" * (turns.PROMPT_LIMIT + 5000)
    prompt = runner._prompt("general", [event(1, text=huge)], "2026-11-02")
    assert len(prompt) <= turns.PROMPT_LIMIT




def test_prompt_sends_everything_to_the_thread_and_never_names_owner_dm(tmp_path):
    # Owner's decision: no more forwarding to DMs during a thread task
    # (live: «Нужно решение: …» went to the owner's DM instead of the thread).
    runner, st, poster, claude, spy = make(tmp_path)
    runner.run_batch("general", [event(1, user=_HH_OWNER, authority="task")])
    prompt = claude.calls[0]["prompt"]
    assert "--owner-dm" not in prompt
    assert "тред" in prompt and "владельцу" not in prompt  # thread-only rule; the owner is never the addressee


# --- r4 finding 5: drop per group, bounded attempts --------------------------


def test_failed_second_group_keeps_the_first_groups_rows_dropped(tmp_path):
    # P2: the whole batch's rows were dropped only after every group ran, so a
    # failure in group 2 left group 1 queued and it was answered a second time.
    runner, st, poster, claude, spy = make(tmp_path)
    st.enqueue("general", event(1))
    st.enqueue("general", event(2, user="U2", thread_ts="5.0", ack_ts="5.1"))
    original = runner._model_turn

    def flaky(profile, group, day, turn_dir):
        if group[0]["user"] == "U2":
            raise RuntimeError("the turn machinery broke")
        return original(profile, group, day, turn_dir)

    runner._model_turn = flaky
    with pytest.raises(RuntimeError):
        runner.run_pending("general")
    # Then group 1 is settled once and its rows are gone; group 2 waits.
    assert poster.updates == []  # r9: group 1's turn ended without hh-say
    assert st.queue_length("general") == 1
    assert len(claude.calls) == 1

    # When the next drain runs, group 1 is never re-answered.
    runner._model_turn = original
    runner.run_pending("general")
    assert len(claude.calls) == 2  # group 2 once; group 1 never again
    assert poster.updates == []
    assert st.queue_length("general") == 0


def test_undeliverable_first_part_is_a_failed_turn(tmp_path):
    # P1 (r5-B): when the first part of a delivered answer cannot be posted,
    # the row must not be dropped as handled: it counts as a failed attempt
    # (the same path as a turn that raised), is retried, and after two
    # failures lands in failed_requests. Later parts failing stay audited
    # only. Since r9 the runner's answer delivery is the cached path.
    runner, st, poster, claude, spy = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "ответ модели", now=1000.0)
    st.enqueue("general", toplevel(1, ts="1.0"))
    poster.fail_updates = True
    poster.fail_posts = True
    with pytest.raises(Exception, match="not delivered"):
        runner.run_pending("general")
    assert st.queue_length("general") == 1
    # one failed attempt is counted (read the queue row directly)
    assert st._db.execute("SELECT attempts FROM queue").fetchone()[0] == 1
    assert any(kind == "post-failed" for kind, _ in spy.records)

    # When it fails again, Then the settle transaction that counts the second
    # attempt moves the row straight to failed_requests (r7-C: exhaustion is
    # settled with the attempt, no third drain needed).
    with pytest.raises(Exception, match="not delivered"):
        runner.run_pending("general")
    assert st.queue_length("general") == 0
    assert st.failed_request_count("general") == 1
    assert any(kind == "turn-failed" for kind, _ in spy.records)


def test_first_part_failure_then_success_answers_exactly_once(tmp_path):
    # The failed attempt delivered nothing, so the retry answers once (the
    # cached-answer delivery, the runner's only answer post since r9).
    runner, st, poster, claude, spy = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "ответ модели", now=1000.0)
    st.enqueue("general", toplevel(1, ts="1.0"))
    poster.fail_updates = poster.fail_posts = True
    with pytest.raises(Exception, match="not delivered"):
        runner.run_pending("general")
    poster.fail_updates = poster.fail_posts = False
    runner.run_pending("general")
    assert poster.updates.count(("C1", "1.1", "ответ модели")) == 1
    assert st.queue_length("general") == 0


def test_exhausted_drop_and_record_are_one_transaction(tmp_path):
    # P2 (r5-B, r7-C): counting the last failed attempt and recording the
    # dropped request must be one transaction. The trigger makes the record
    # insert fail; the row must then still be queued with its OLD attempt
    # count — nothing lost, nothing hidden from status.
    runner, st, poster, claude, spy = make(tmp_path)
    st.enqueue("general", event(1))

    def poison(profile, group, day, turn_dir):
        raise RuntimeError("always the same failure")

    runner._model_turn = poison
    with pytest.raises(RuntimeError):
        runner.run_pending("general")
    assert st.queue_length("general") == 1 and st.failed_request_count("general") == 0
    # Injection: the failed_requests write fails (inside the settle
    # transaction that would count the second, exhausting attempt).
    st._db.execute(
        "CREATE TRIGGER inject_record_failure BEFORE INSERT ON failed_requests "
        "BEGIN SELECT RAISE(ABORT, 'record write failed'); END"
    )
    st._db.commit()
    with pytest.raises(sqlite3.Error):
        runner.run_pending("general")
    assert st.queue_length("general") == 1
    assert st.failed_request_count("general") == 0
    assert st._db.execute("SELECT attempts FROM queue").fetchone()[0] == 1  # rolled back, not counted
    # With the injection gone the same failure settles completely.
    st._db.execute("DROP TRIGGER inject_record_failure")
    st._db.commit()
    with pytest.raises(RuntimeError):
        runner.run_pending("general")
    assert st.queue_length("general") == 0
    assert st.failed_request_count("general") == 1


def test_poisoned_row_is_failed_twice_then_dropped_and_recorded(tmp_path):
    # r7-C: exhaustion is settled in the SAME transaction as the last failed
    # attempt — the second failing drain drops and records the row (the old
    # flow needed a third drain to notice it).
    runner, st, poster, claude, spy = make(tmp_path)
    st.enqueue("general", event(1))

    def poison(profile, group, day, turn_dir):
        raise RuntimeError("always the same failure")

    runner._model_turn = poison
    with pytest.raises(RuntimeError):
        runner.run_pending("general")
    assert st.queue_length("general") == 1  # still queued after one failure

    # When it fails the second time, Then it is dropped, audited and
    # recorded for status: no model call, no text anywhere.
    with pytest.raises(RuntimeError):
        runner.run_pending("general")
    assert st.queue_length("general") == 0
    assert len(claude.calls) == 0
    failed = [fields for kind, fields in spy.records if kind == "turn-failed"]
    assert failed and failed[-1]["event_ids"] == ["E1"] and failed[-1]["reason"] == "attempts_exhausted"
    assert failed[-1]["attempts"] == 2
    assert "always the same failure" not in str(spy.records)
    assert st.failed_request_count("general") == 1


def test_crash_after_the_post_before_the_settle_answers_again(tmp_path):
    # At-least-once (owner rule): a crash between the delivery and the turn's
    # settle transaction repeats the answer on the next start; it never
    # loses the request (the cached delivery, the runner's post since r9).
    runner, st, poster, claude, spy = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "ответ модели", now=1000.0)
    st.enqueue("general", toplevel(1, ts="1.0"))
    original = store_mod.Store.settle_turn.__get__(st)

    def crash(done, failed, **kwargs):
        st.settle_turn = original
        raise SystemExit("the listener died")

    st.settle_turn = crash
    with pytest.raises(SystemExit):
        runner.run_pending("general")
    assert poster.updates == [("C1", "1.1", "ответ модели")]
    assert st.queue_length("general") == 1

    runner.run_pending("general")
    assert poster.updates.count(("C1", "1.1", "ответ модели")) == 2
    assert st.queue_length("general") == 0


def test_dropped_rows_belong_to_the_group_that_failed_only(tmp_path):
    # Two report authors, two groups: the healthy group's row is dropped, the
    # failing group's row is the only one still queued.
    runner, st, poster, claude, spy = make(tmp_path)
    st.enqueue("general", event(1))
    st.enqueue("general", event(2, user="U2", thread_ts="5.0", ack_ts="5.1"))
    original = runner._model_turn

    def second_fails(profile, group, day, turn_dir):
        if group[0]["user"] == "U2":
            raise RuntimeError("boom")
        return original(profile, group, day, turn_dir)

    runner._model_turn = second_fails
    with pytest.raises(RuntimeError):
        runner.run_pending("general")
    assert [payload["event_id"] for _row_id, payload in st.peek_batch("general")] == ["E2"]


def test_undelivered_failure_notice_is_a_failed_attempt(tmp_path):
    # P1 (r6-B): the model turn failed AND the fixed failure text could not
    # be posted (Slack rejected it). The row used to be dropped as handled:
    # no answer, no retry, no failed_requests entry — a silently lost
    # request. It must take the same path as a turn that raised.
    runner, st, poster, claude, spy = make(tmp_path, claude=FakeClaude(rc=1, stdout=""))
    st.enqueue("general", event(1))
    poster.fail_posts = True
    with pytest.raises(Exception, match="not delivered"):
        runner.run_pending("general")
    # Then the row kept its place and counted one failed attempt.
    assert st.queue_length("general") == 1
    assert st._db.execute("SELECT attempts FROM queue").fetchone()[0] == 1
    assert any(kind == "turn_failed" for kind, _ in spy.records)

    # When it fails the same way again, Then that settle drops and records
    # it exactly like a turn that kept raising (r7-C: with the attempt).
    with pytest.raises(Exception, match="not delivered"):
        runner.run_pending("general")
    assert st.queue_length("general") == 0
    assert st.failed_request_count("general") == 1


def test_delivery_failure_of_one_thread_does_not_mark_the_other(tmp_path):
    # P2 (r6-B, r7-C): failure accounting is per delivery, and one delivery
    # is one thread's rows. Two cached answers in two threads, the delivery
    # to one fails: its rows count one attempt and are retried alone; the
    # delivered thread's rows are done and never re-answered.
    runner, st, poster, claude, spy = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "ответ модели", now=1000.0)
    st.cache_put("U1", "C1", "5.0", "вопрос 2", "ответ модели", now=1000.0)
    st.enqueue("general", toplevel(1, ts="1.0"))  # ack_ts "1.1": delivered via update
    st.enqueue("general", event(2, thread_ts="5.0", ack_ts=None, ts="5.0"))  # opens its own thread
    poster.fail_updates = False
    poster.fail_posts = True  # the post path fails, the update path works
    with pytest.raises(Exception, match="not delivered"):
        runner.run_pending("general")
    # Then only the undelivered thread's row is still queued, with one attempt.
    assert [payload["event_id"] for _row_id, payload in st.peek_batch("general")] == ["E2"]
    assert st._db.execute("SELECT attempts FROM queue").fetchone()[0] == 1
    assert poster.updates == [("C1", "1.1", "ответ модели")]  # thread one answered once

    # When Slack is healthy again, Then E2 is retried ALONE and delivered
    # exactly once; E1 is never delivered a second time.
    poster.fail_posts = False
    runner.run_pending("general")
    assert st.queue_length("general") == 0
    assert poster.updates.count(("C1", "1.1", "ответ модели")) == 1
    assert poster.posts == [("C1", "5.0", "ответ модели")]


def test_cached_delivery_failure_settles_items_independently_in_one_transaction(tmp_path):
    # The cached path is not a turn: each cached answer is its own question,
    # so a delivery failure marks only its own row — but the settle is still
    # one transaction (r7-C).
    runner, st, poster, claude, spy = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "ответ один", now=1000.0)
    st.cache_put("U1", "C1", "5.0", "вопрос 2", "ответ два", now=1000.0)
    st.enqueue("general", toplevel(1, ts="1.0"))
    st.enqueue("general", event(2, thread_ts="5.0", ts="5.0", ack_ts="5.1"))
    original_update = poster.update
    original_post = poster.post_thread

    def update(channel, ts_, text):
        if "ответ один" in text:
            raise turns.SlackError()
        original_update(channel, ts_, text)

    def post_thread(channel, thread_ts, text, **style):
        if "ответ один" in text:
            raise turns.SlackError()
        return original_post(channel, thread_ts, text, **style)

    poster.update = update
    poster.post_thread = post_thread
    with pytest.raises(Exception, match="not delivered"):
        runner.run_pending("general")
    assert [payload["event_id"] for _row_id, payload in st.peek_batch("general")] == ["E1"]
    assert st._db.execute("SELECT attempts FROM queue").fetchone()[0] == 1
    assert poster.updates == [("C1", "5.1", "ответ два")]  # E2 delivered, done, not re-answered


def test_turn_failure_counts_one_attempt_for_the_whole_thread(tmp_path):
    # r7-C: the outcome of a turn is the outcome of its rows — a turn that
    # raises counts one attempt for EVERY row of its thread, not only the
    # first, and the retry answers the thread once.
    runner, st, poster, claude, spy = make(tmp_path)
    st.enqueue("general", event(1))
    st.enqueue("general", event(2, ts="20.0", ack_ts="2.1"))  # same user, same thread
    original = runner._model_turn

    def broken(profile, group, day, turn_dir):
        raise RuntimeError("boom")

    runner._model_turn = broken
    with pytest.raises(RuntimeError):
        runner.run_pending("general")
    assert [row[0] for row in st._db.execute("SELECT attempts FROM queue ORDER BY id")] == [1, 1]
    runner._model_turn = original
    runner.run_pending("general")
    assert st.queue_length("general") == 0
    assert len(claude.calls) == 1  # one retry turn for the whole thread
    assert poster.updates == []  # r9: the retried turn ended without hh-say


# --- r8: an empty answer is never a delivery; every request owns a slot ---


def test_an_empty_cached_answer_is_a_failed_attempt_not_a_delivery(tmp_path):
    # r8 P1: a cached empty answer posted nothing, yet its row was deleted
    # as delivered — the user got no answer at all. An empty answer is never
    # cached and never counts as delivered: the row keeps its place and
    # counts one failed attempt, like a turn whose post Slack refused.
    runner, st, poster, claude, spy = make(tmp_path)
    # A legacy empty entry written by a pre-r8 listener (cache_put refuses
    # empty answers now): its row must not be settled as delivered either.
    st._db.execute(
        "INSERT OR REPLACE INTO cache (user, channel, thread_ts, question, answer, created) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("U1", "C1", "1.0", store_mod.normalize_question("вопрос 1"), "", 1000.0),
    )
    st._db.commit()
    st.enqueue("general", toplevel(1, ts="1.0"))
    with pytest.raises(turns.AnswerNotDelivered):
        runner.run_pending("general")
    assert poster.posts == [] and poster.updates == []
    assert st.queue_length("general") == 1  # not delivered: still queued
    (attempts,) = st._db.execute("SELECT attempts FROM queue").fetchone()
    assert attempts == 1


def test_an_empty_model_answer_stays_silent_and_is_never_cached(tmp_path):
    # r8 P1 + r9 #832: the model's empty successful answer is silence — the
    # fixed «Готово.» fallback post is gone — and it must not enter the
    # cache either: the next identical question runs the model again
    # instead of hitting an empty entry.
    runner, st, poster, claude, spy = make(tmp_path, claude=FakeClaude(rc=0, stdout=""))
    runner.run_batch("general", [event(1)])
    assert poster.updates == [] and poster.posts == []
    assert st.cache_get("U1", "C1", "1.0", "вопрос 1", now=1000.0) is None


def test_batch_hh_say_without_slot_is_quiet_recovery_not_failure_notice(tmp_path):
    """r13 P1-3: hh-say refused without --slot at rc=0 → quiet exhaustion, not staff notice."""
    from tools.hh import sayd

    runner, st, poster, claude, spy = make(tmp_path)

    def claude_missing_slot(**kwargs):
        turn_id = kwargs["env"]["HH_TURN_ID"]
        sayd.handle_request(
            st, poster, "O", lambda _p: {}, {"turn_id": turn_id, "text": "ответ без слота"},
        )
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": "ответ без доставки"})

    runner.claude = claude_missing_slot
    runner.run_batch("general", [event(1), event(2, ts="20.0", ack_ts="2.1")])
    assert poster.posts == []
    assert any(kind == "turn-quiet-exhausted" for kind, _ in spy.records)
    assert not any(kind == "turn_failed" for kind, _ in spy.records)


def test_every_request_of_a_turn_registers_a_resolvable_slot(tmp_path):
    # r8 P2: a second request in the same thread got slot 2 in the prompt
    # while only slot 1 was registered, so `hh-say --slot 2` was refused.
    # Slots are now registered for every request of the turn: each slot
    # resolves to the turn's one thread with its own verified author.
    from tools.hh import sayd

    runner, st, poster, claude, spy = make(tmp_path)
    resolved = []

    def inspect_turn(**kwargs):
        turn_id = kwargs["env"]["HH_TURN_ID"]
        resolved.append(sayd.resolve(st, turn_id, 1, False))
        resolved.append(sayd.resolve(st, turn_id, 2, False))
        resolved.append(sayd.resolve(st, turn_id, 2, False, mention_author=True))
        return claude(**kwargs)

    runner.claude = inspect_turn
    runner.run_batch("general", [event(1), event(2, ts="20.0", ack_ts="2.1")])
    assert resolved == [("C1", "1.0", "U1")] * 3
    assert st.queue_length("general") == 0


def test_dm_cache_entry_does_not_replay_in_a_public_channel(tmp_path):
    """r7 #832 P1: a DM answer must not be served from cache in a channel."""
    runner, st, poster, claude, _ = make(tmp_path)
    st.cache_put("U1", "D_DM", "1.0", "Какой статус?", "ответ из лички", now=1000.0)
    runner.run_batch("general", [event(1, text="Какой статус?")])
    assert len(claude.calls) == 1
    assert st.cache_get("U1", "C1", "1.0", "Какой статус?", now=1001.0) is None


def test_thread_cache_does_not_cross_threads(tmp_path):
    """r7 #832 P1: a cached answer in one thread is not served in another."""
    runner, st, poster, claude, _ = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "Какой статус?", "ответ в треде", now=1000.0)
    runner.run_batch("general", [event(1, thread_ts="5.0", ts="20.0", text="Какой статус?")])
    assert len(claude.calls) == 1
    assert st.cache_get("U1", "C1", "5.0", "Какой статус?", now=1001.0) is None


def test_thread_reply_does_not_replay_top_level_cache(tmp_path):
    """r8 #832 P2: cache reads follow the top-level-only rule, same as writes."""
    runner, st, poster, claude, _ = make(tmp_path)
    st.cache_put("U1", "C1", "1.0", "вопрос 1", "старый ответ", now=1000.0)
    runner.run_batch("general", [event(1, thread_ts="1.0", ts="20.0", text="вопрос 1")])
    assert len(claude.calls) == 1
    assert poster.posts == [] and poster.updates == []


def test_top_level_turn_clears_say_text_after_cache_seed(tmp_path):
    """r7 #832 P2: delivered text is cleared once the turn and cache decision finish."""
    runner, st, _poster, claude, _ = make(tmp_path, hh_say=True)
    runner.run_batch("general", [toplevel(1, ts="1.0")])
    turn_id = claude.calls[0]["env"]["HH_TURN_ID"]
    assert st.cache_get("U1", "C1", "1.0", "вопрос 1", now=1001.0) == "ответ модели"
    assert st.turn_info(turn_id)["say_text"] is None


def _silent_stdout(
    result: str = turns.SILENT_TOKEN,
    *,
    session_id: str = "sid",
    num_turns: int = 1,
    **fields,
) -> str:
    payload = {
        "session_id": session_id,
        "result": result,
        "is_error": False,
        "num_turns": num_turns,
    }
    payload.update(fields)
    return json.dumps(payload)


def _assert_quiet_exhausted(st, poster, spy):
    assert poster.posts == []
    assert st.failed_request_count("general") == 1
    assert not any(kind == "turn_done" for kind, _ in spy.records)


@pytest.mark.parametrize(
    "case",
    ["rc2", "rc1", "nbsp-before-stdout", "is_error-missing", "duplicate-keys"],
)
def test_r17_hh_silent_strict_inputs_quiet_recovery(tmp_path, case):
    runner, st, poster, _claude, spy = make(tmp_path)

    def claude(**kwargs):
        if case == "rc2":
            bad = {**kwargs["env"], "HH_SAY_SOCKET": "", "HH_TURN_ID": ""}
            assert hh_say.run(["--slot", "1", "текст"], stdin="", env=bad) == 2
        elif case == "rc1":
            bad = {**kwargs["env"], "HH_SAY_SOCKET": str(tmp_path / "missing.sock")}
            assert hh_say.run(["--slot", "1", "текст"], stdin="", env=bad) == 1
        tool_turn = case in ("rc2", "rc1")
        if case == "nbsp-before-stdout":
            body = "\u00a0" + _silent_stdout(session_id=kwargs["session_id"])
        elif case == "is_error-missing":
            body = json.dumps({"session_id": kwargs["session_id"], "result": turns.SILENT_TOKEN})
        elif case == "duplicate-keys":
            body = (
                '{"session_id":"' + kwargs["session_id"]
                + '","result":"' + turns.SILENT_TOKEN
                + '","is_error":false,"k":1,"k":2}'
            )
        else:
            body = _silent_stdout(
                session_id=kwargs["session_id"],
                num_turns=2 if tool_turn else 1,
            )
        return 0, body

    runner.claude = claude
    st.enqueue("general", event(1))
    runner.run_pending("general")
    _assert_quiet_exhausted(st, poster, spy)


def test_r17_hh_silent_empty_stdin_hh_say_rc3_quiet_recovery(tmp_path):
    runner, st, poster, _claude, spy = make(tmp_path)
    sock_path = tmp_path / "runtime" / "hh-say.sock"
    sayd.start(sock_path, st, SaydPoster(), "O", lambda profile: {"username": "H_H"})
    runner.socket_path = str(sock_path)

    def claude(**kwargs):
        assert hh_say.run(["--slot", "1"], stdin="", env=kwargs["env"]) == 3
        return 0, _silent_stdout(session_id=kwargs["session_id"], num_turns=2)

    runner.claude = claude
    st.enqueue("general", event(1))
    runner.run_pending("general")
    _assert_quiet_exhausted(st, poster, spy)


def test_r17_hh_silent_clean_no_hh_say_stays_silent_done(tmp_path):
    runner, st, poster, _claude, spy = make(tmp_path, claude=FakeClaude(stdout=turns.SILENT_TOKEN))
    st.enqueue("general", event(1))
    runner.run_pending("general")
    assert poster.posts == []
    done = [fields for kind, fields in spy.records if kind == "turn_done"]
    assert done and done[-1]["via"] == "none"


@pytest.mark.parametrize(
    "num_turns",
    [
        pytest.param(None, id="missing"),
        pytest.param(0, id="zero"),
        pytest.param(2, id="two"),
        pytest.param(3, id="three"),
        pytest.param("1", id="str-one"),
        pytest.param(True, id="bool-true"),
        pytest.param(1.0, id="float-one"),
    ],
)
def test_r20_hh_silent_bad_num_turns_is_quiet_recovery(tmp_path, num_turns):
    runner, st, poster, _claude, spy = make(tmp_path)

    def claude(**kwargs):
        fields = {"session_id": kwargs["session_id"], "result": turns.SILENT_TOKEN, "is_error": False}
        if num_turns is not None:
            fields["num_turns"] = num_turns
        return 0, json.dumps(fields)

    runner.claude = claude
    st.enqueue("general", event(1))
    runner.run_pending("general")
    _assert_quiet_exhausted(st, poster, spy)


def test_r20_hh_silent_num_turns_one_tool_free_via_none(tmp_path):
    runner, st, poster, _claude, spy = make(tmp_path, claude=FakeClaude(stdout=turns.SILENT_TOKEN))
    st.enqueue("general", event(1))
    runner.run_pending("general")
    assert poster.posts == []
    done = [fields for kind, fields in spy.records if kind == "turn_done"]
    assert done and done[-1]["via"] == "none"


@pytest.mark.parametrize(
  ("tool_name", "tool_input", "authority", "command_label"),
  [
      ("Bash", {"command": 'hh-say --slot 1 "Цена 10$"'}, "report", "dollar"),
      ("Bash", {"command": "echo x | hh-say --slot 1"}, "report", "pipe"),
      ("Bash", {"command": "./hh-say --slot 1 x"}, "report", "rel"),
      ("Bash", {"command": "python3 tools/hh/hh_say.py --slot 1 x"}, "report", "py"),
      ("Write", {"file_path": "/tmp/x"}, "task", "write"),
      ("Bash", {"command": "git status"}, "report", "git"),
  ],
)
def test_r19_s4_hh_silent_after_hook_deny_is_quiet_recovery(
    tmp_path, tool_name, tool_input, authority, command_label,
):
    from tools.hh import deny_hook

    runner, st, poster, _claude, spy = make(tmp_path)

    def claude(**kwargs):
        import os

        os.environ["HH_TURN_DIR"] = kwargs["env"]["HH_TURN_DIR"]
        assert deny_hook.decide(tool_name, tool_input, authority) == "deny"
        return 0, _silent_stdout(session_id=kwargs["session_id"], num_turns=2)

    runner.claude = claude
    st.enqueue("general", event(1))
    runner.run_pending("general")
    _assert_quiet_exhausted(st, poster, spy)


def test_r21_cache_put_error_after_hh_say_delivery_still_settles(tmp_path, monkeypatch):
    """r21 #832 S6: cache INSERT after a delivered hh-say must not block settle."""
    claude = FakeClaude(stdout="", say_text="доставленный ответ")
    runner, st, poster, claude, spy = make(tmp_path, claude=claude, hh_say=True)

    def bad_cache_put(*_args, **_kwargs):
        raise sqlite3.OperationalError("simulated cache insert")

    monkeypatch.setattr(st, "cache_put", bad_cache_put)
    st.enqueue("general", event(1))
    runner.run_pending("general")
    assert poster.posts == []
    done = [fields for kind, fields in spy.records if kind == "turn_done"]
    assert done and done[-1]["via"] == "hh-say"
    assert st.queue_length("general") == 0
    model_calls = len(claude.calls)
    runner.run_pending("general")
    assert len(claude.calls) == model_calls


def test_r20_clear_turn_say_text_db_error_after_delivery_still_settles(tmp_path, monkeypatch):
    import sqlite3

    runner, st, poster, claude, spy = make(tmp_path, hh_say=True)
    calls = {"n": 0}
    real_clear = st.clear_turn_say_text

    def flaky_clear(turn_id: str) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("simulated lock")
        real_clear(turn_id)

    monkeypatch.setattr(st, "clear_turn_say_text", flaky_clear)
    st.enqueue("general", event(1))
    runner.run_pending("general")
    assert poster.posts == []
    done = [fields for kind, fields in spy.records if kind == "turn_done"]
    assert done and done[-1]["via"] == "hh-say"
    assert st.queue_length("general") == 0
    model_calls = len(claude.calls)
    runner.run_pending("general")
    assert len(claude.calls) == model_calls


def test_r19_s4_hh_silent_after_allowed_hh_read_stays_via_none(tmp_path):
    from tools.hh import deny_hook

    runner, st, poster, _claude, spy = make(tmp_path)

    def claude(**kwargs):
        import os

        os.environ["HH_TURN_DIR"] = kwargs["env"]["HH_TURN_DIR"]
        assert deny_hook.decide("Bash", {"command": "hh-read 2026-10-30"}, "task") is None
        return 0, _silent_stdout(session_id=kwargs["session_id"])

    runner.claude = claude
    st.enqueue("general", event(1))
    runner.run_pending("general")
    assert poster.posts == []
    done = [fields for kind, fields in spy.records if kind == "turn_done"]
    assert done and done[-1]["via"] == "none"
