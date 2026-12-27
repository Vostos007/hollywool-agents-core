"""Listener decision logic: dedupe, gate, service path, ack, enqueue.

Given/When/Then per case. External boundaries (Slack WebClient, turn runner)
are fakes; the decisions themselves are real.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import dataclasses
import sqlite3
import time
from types import SimpleNamespace

import pytest

from tools.hh import commands, listener, store as store_mod
from tools.hh.routing import load_routes
from pathlib import Path

ROUTES = load_routes(Path(__file__).resolve().parents[1] / "tools/hh/routes.toml")
BOT = "UBOT"
OWNER = _HH_OWNER


@dataclasses.dataclass
class FakePoster:
    posts: list = dataclasses.field(default_factory=list)
    updates: list = dataclasses.field(default_factory=list)
    fail_on_text: str | None = None
    thread_messages: dict = dataclasses.field(default_factory=dict)
    reactions: list = dataclasses.field(default_factory=list)
    fail_reactions: bool = False
    private: list = dataclasses.field(default_factory=list)

    def open_dm(self, user_id):
        return f"D:{user_id}"

    def post(self, channel, text, **kwargs):
        self.private.append((channel, text))
        return f"{len(self.private)}.0"

    def post_thread(self, channel, thread_ts, text, **style):
        if self.fail_on_text and self.fail_on_text in text:
            raise listener.SlackError()
        self.posts.append((channel, thread_ts, text, style))
        return f"{len(self.posts)}.0"

    def post_ticket_notice(self, channel, thread_ts, text, marker):
        return self.post_thread(channel, thread_ts, f"{text}\n{marker}")

    def update(self, channel, ts, text):
        self.updates.append((channel, ts, text))

    def replies(self, channel, thread_ts, limit, cursor=None):
        messages = self.thread_messages.get((channel, thread_ts), [])
        start = int(cursor or 0)
        page = messages[start:start + limit]
        nxt = start + limit
        return page, (str(nxt) if nxt < len(messages) else None)

    def add_reaction(self, channel, ts, name):
        if self.fail_reactions:
            raise listener.SlackError()
        self.reactions.append((channel, ts, name))


class FakeSocketClient:
    def __init__(self):
        self.responses = []

    def send_socket_mode_response(self, response):
        if not isinstance(response, dict):
            if not callable(getattr(response, "to_dict", None)):
                raise TypeError("expected a SocketModeResponse-like object or dict")
            response = response.to_dict()
        if not isinstance(response, dict) or set(response) != {"envelope_id"}:
            raise TypeError("expected an envelope_id-only response")
        self.responses.append(response)


class RunnerSpy:
    def __init__(self):
        self.calls = []

    def __call__(self, profile):
        self.calls.append(profile)


class AuditSpy:
    def __init__(self):
        self.records = []

    def record(self, kind, **fields):
        self.records.append((kind, fields))


def no_intake_routes() -> dict:
    """The shipped routes with intake switched off: the old mention-only regime.

    Pins that a routed channel is not automatically an intake channel.
    """
    return {**ROUTES, "intake": {"channels": []}}


def make_listener(tmp_path, *, poster=None, runner=None, audit_spy=None, routes=None, gh=None):
    st = store_mod.Store(tmp_path / "state.db")
    poster = poster or FakePoster()
    runner = runner or RunnerSpy()
    audit_spy = audit_spy or AuditSpy()
    eng = listener.Listener(
        routes=routes or ROUTES,
        bot_user=BOT,
        owner_id=OWNER,
        store=st,
        audit=audit_spy,
        poster=poster,
        turn_runner=runner,
        day=lambda: "2026-11-02",
        gh=gh,
    )
    return eng, st, poster, runner, audit_spy


def drain(eng) -> list[tuple[str, str]]:
    """Process inbox rows synchronously (the worker loop's pass, by hand):
    tests never start the thread, so this is deterministic. A row left for a
    later retry ends the pass, exactly like in the worker loop."""
    decisions = []
    while True:
        done = eng.process_one()
        if done is None:
            return decisions
        decisions.append(done)
        if done[1] == "retrying":
            return decisions


def mention_event(**over):
    event = {
        "type": "app_mention",
        "channel": "COTHER",
        "ts": "10.0",
        "user": "U1",
        "text": f"<@{BOT}> как дела?",
    }
    event.update(over)
    return event


def test_app_mention_gets_ack_in_thread_and_is_enqueued(tmp_path):
    eng, st, poster, runner, spy = make_listener(tmp_path)
    decision = eng.handle_envelope("E1", mention_event())
    # The quiet ack is an eyes reaction on the triggering message.
    assert poster.reactions == [("COTHER", "10.0", "eyes")]
    assert poster.posts == []
    assert decision == "queued"
    assert runner.calls == ["general"]
    batch = st.pop_batch("general")
    assert batch[0]["event_id"] == "E1" and batch[0]["thread_ts"] == "10.0"
    assert batch[0]["ack_ts"] is None  # nothing to update in place later
    assert batch[0]["authority"] == "report"  # U1 is not a task author


def test_reaction_failure_falls_back_to_the_text_ack(tmp_path):
    # Given reactions:write is missing (or the call fails)
    eng, st, poster, runner, spy = make_listener(tmp_path)
    poster.fail_reactions = True
    assert eng.handle_envelope("E1", mention_event()) == "queued"
    # Then the old text ack keeps working, with its ts for in-place update.
    assert poster.reactions == []
    assert poster.posts == [("COTHER", "10.0", "Вижу ваше сообщение. Если непонятно, просто напишите сюда.", {})]
    batch = st.pop_batch("general")
    assert batch[0]["ack_ts"] == "1.0"


def test_both_ack_forms_failing_still_queues_the_request(tmp_path):
    # P1: the channel+ts claim was taken before the ack, so both acks failing
    # returned "ack-failed" with the request never queued — and a retry was
    # then rejected as a duplicate: a staff complaint lost for ever.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    poster.fail_reactions = True
    poster.fail_on_text = listener.ACK_TEXT
    assert eng.handle_envelope("E1", mention_event()) == "queued"
    assert st.queue_length("general") == 1 and runner.calls == ["general"]
    assert any(kind == "ack-failed" for kind, _ in spy.records)


def test_a_stop_inside_the_outcome_transaction_leaves_the_row_pending(tmp_path):
    # r7-A: the claims, the queue row and the inbox delete are ONE
    # transaction. A process stop inside that write (injected as
    # SystemExit: no except-handler can compensate it, exactly like SIGKILL)
    # must persist nothing — the row stays pending in the inbox and the
    # restart processes it exactly once more.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    real_dumps = store_mod.json.dumps
    seen = []

    def dead_mid_outcome(*args, **kwargs):
        seen.append(1)
        if len(seen) == 2:  # the first dumps files the inbox, the second queues
            store_mod.json.dumps = real_dumps  # the restarted process is healthy
            raise SystemExit("the listener died inside the outcome transaction")
        return real_dumps(*args, **kwargs)

    store_mod.json.dumps = dead_mid_outcome
    try:
        with pytest.raises(SystemExit):
            eng.handle_envelope("E1", mention_event())
    finally:
        store_mod.json.dumps = real_dumps
    # Then nothing was decided: the row is still pending, nothing claimed.
    assert st.queue_length("general") == 0
    assert st.message_claimed("COTHER", "10.0") is False
    assert st.inbox_count() == 1
    # When the restart processes the leftover row, Then it is queued and
    # answered exactly once.
    assert eng.process_one() == ("E1", "queued")
    assert st.queue_length("general") == 1 and st.inbox_count() == 0
    assert runner.calls == ["general"]
    assert len(poster.reactions) == 1
    assert eng.handle_envelope("E1", mention_event()) == "duplicate"


def test_ack_failure_then_catchup_answers_the_message_exactly_once(tmp_path):
    # Given the ack failed both ways, When the catch-up scan finds the same
    # message, Then the request is answered once, never lost and never twice.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    poster.fail_reactions = True
    poster.fail_on_text = listener.ACK_TEXT
    event = mention_event()
    assert eng.handle_envelope("E-LIVE", event) == "queued"
    assert eng.handle_envelope(f"catchup:COTHER:{event['ts']}", event) == "duplicate"
    assert st.queue_length("general") == 1
    assert runner.calls == ["general"]
    assert len([kind for kind, _ in spy.records if kind == "ack-failed"]) == 1


def test_dm_routes_like_a_mention(tmp_path):
    eng, st, poster, runner, spy = make_listener(tmp_path)
    event = mention_event(type="message", channel="D123", channel_type="im", text="как дела?")
    assert eng.handle_envelope("E2", event) == "queued"
    assert runner.calls == ["general"]


def test_unrouted_channel_message_is_ignored_without_model(tmp_path):
    eng, st, poster, runner, spy = make_listener(tmp_path)
    event = mention_event(type="message", channel="CUNKNOWN", channel_type="channel", text="привет")
    assert eng.handle_envelope("E3", event) == "ignored"
    assert poster.posts == [] and runner.calls == []


def test_plain_message_in_routed_non_intake_channel_never_reaches_model(tmp_path):
    # A routed channel without [intake]: only @H_H mentions are handled there.
    eng, _st, poster, runner, _spy = make_listener(tmp_path, routes=no_intake_routes())
    event = mention_event(type="message", channel=_HH_INTAKE, channel_type="channel", text="пропали баллы")
    assert eng.handle_envelope("E4", event) == "not-model"
    assert poster.posts == [] and runner.calls == []


def test_owner_follow_up_in_bot_thread_is_queued_like_a_mention(tmp_path):
    # Given the bot already answered in this thread (the store knows it) and
    # the owner posts a plain follow-up without any mention
    eng, st, poster, runner, spy = make_listener(tmp_path)
    st.remember_thread(_HH_INTAKE, "10.0", trigger_ts="10.0")
    event = mention_event(type="message", user=_HH_OWNER, channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="10.0", ts="11.0", text="ну что там?")
    # Then it is handled exactly like a mention: same ack, same queue, task authority.
    assert eng.handle_envelope("E5", event) == "queued"
    assert poster.reactions == [(_HH_INTAKE, "11.0", "eyes")]
    batch = st.pop_batch("loyalty-intake")
    assert batch[0]["event_id"] == "E5" and batch[0]["thread_ts"] == "10.0"
    assert batch[0]["authority"] == "task"
    assert runner.calls == ["loyalty-intake"]


@pytest.mark.parametrize("first_type", ["message", "app_mention"])
def test_history_registration_admits_late_replies_since_bot_joined(tmp_path, first_type):
    # Given an unregistered thread where the bot first replied at 10
    eng, st, poster, _, _ = make_listener(tmp_path)
    channel, root = _HH_INTAKE, "1.0"
    poster.thread_messages = {(channel, root): [{"user": BOT, "ts": ts} for ts in ("10.0", "25.0")]}
    event = mention_event(type="message", channel=channel, channel_type="channel",
                          user="USTRANGER", thread_ts=root, ts="30.0", text="баллы пропали")
    # When the reply at 30 arrives first
    assert eng.handle_envelope("E30", dict(event, type=first_type)) == "queued"
    # Then live admission starts at 10 but catch-up starts at 30
    assert st.thread_trigger(channel, root) == "10.0"
    assert st.thread_reply_cursor(channel, root) == "30.0"
    assert eng.handle_envelope("E20", dict(event, ts="20.0")) == "queued"
    assert eng.handle_envelope("E5", dict(event, ts="5.0")) == "not-model"


@pytest.mark.parametrize("root", [None, "10.0"])
def test_top_level_mention_skips_history(tmp_path, root):
    eng, _, poster, _, _ = make_listener(tmp_path)
    poster.replies = lambda *args: pytest.fail("unexpected thread lookup")
    assert eng.handle_envelope("E1", mention_event(thread_ts=root)) == "queued"


@pytest.mark.parametrize("channel,kind,subtype,outcome", [
    ("D123", "im", "me_message", "queued"),
    (_HH_INTAKE, "channel", "bot_message", "ignored"),
])
def test_staff_action_and_bot_subtypes(tmp_path, channel, kind, subtype, outcome):
    eng, *_ = make_listener(tmp_path)
    event = mention_event(type="message", channel=channel, channel_type=kind, subtype=subtype)
    assert eng.handle_envelope("E1", event) == outcome


def test_owner_follow_up_found_via_replies_and_remembered(tmp_path):
    # Given a thread that predates the store record but has a bot answer in it
    eng, st, poster, runner, spy = make_listener(tmp_path)
    poster.thread_messages = {(_HH_INTAKE, "10.0"): [{"user": BOT, "text": "ответ бота", "ts": "10.5"}]}
    event = mention_event(type="message", user=_HH_OWNER, channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="10.0", ts="12.0", text="дальше что?")
    assert eng.handle_envelope("E6", event) == "queued"
    # Then the check came from conversations.replies and is now remembered.
    assert st.known_thread(_HH_INTAKE, "10.0")


def test_limited_user_bug_report_in_bot_thread_gets_report_authority(tmp_path):
    # Given a bot thread, a staff member can report a bug without a mention.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    st.remember_thread(_HH_INTAKE, "10.0", trigger_ts="10.0")
    event = mention_event(type="message", user="USTRANGER", channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="10.0", ts="12.0", text="баллы пропали")
    # When the report arrives, it is queued without task authority.
    assert eng.handle_envelope("E-limited", event) == "queued"
    assert st.pop_batch("loyalty-intake")[0]["authority"] == "report"


def test_stranger_follow_up_in_bot_thread_is_queued_as_report(tmp_path):
    # Given a thread the bot participates in, a stranger has report authority.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    st.remember_thread(_HH_INTAKE, "10.0", trigger_ts="10.0")
    event = mention_event(type="message", user="USTRANGER", channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="10.0", ts="11.0", text="вставлю и свои пять копеек")
    assert eng.handle_envelope("E7", event) == "queued"
    assert st.pop_batch("loyalty-intake")[0]["authority"] == "report"


def test_follow_up_in_thread_where_bot_never_posted_is_not_model(tmp_path):
    # Given a thread with no bot participation (store empty, replies foreign)
    eng, st, poster, runner, spy = make_listener(tmp_path)
    poster.thread_messages = {(_HH_INTAKE, "10.0"): [{"user": "U1", "text": "чужой тред", "ts": "10.1"}]}
    event = mention_event(type="message", user=_HH_OWNER, channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="10.0", ts="11.0", text="а тут я без тега")
    assert eng.handle_envelope("E8", event) == "not-model"
    assert poster.posts == [] and runner.calls == []


def test_thread_root_without_mention_is_not_model_outside_intake(tmp_path):
    # Given the owner posts a fresh top-level message (thread_ts == ts or
    # absent) in a routed channel that is NOT an intake channel
    eng, st, poster, runner, _spy = make_listener(tmp_path, routes=no_intake_routes())
    st.remember_thread(_HH_INTAKE, "9.0")  # an older thread must not help
    event = mention_event(type="message", user=_HH_OWNER, channel=_HH_INTAKE,
                          channel_type="channel", ts="11.0", text="новая тема")
    assert eng.handle_envelope("E9", event) == "not-model"
    event_with_root_ts = mention_event(type="message", user=_HH_OWNER, channel=_HH_INTAKE,
                                       channel_type="channel", thread_ts="12.0", ts="12.0", text="корень треда")
    assert eng.handle_envelope("E10", event_with_root_ts) == "not-model"
    assert poster.posts == [] and runner.calls == []


# --- intake channel: every staff top-level message is a request (20.11.2026) ---


def test_intake_toplevel_from_staff_is_queued_as_report(tmp_path):
    # Given an intake channel, When any staff member posts
    # a plain top-level message without a mention, Then it reaches the model
    # as a read-only report on the channel's profile.
    eng, st, poster, runner, _spy = make_listener(tmp_path)
    event = mention_event(type="message", user="USTAFF77", channel=_HH_INTAKE,
                          channel_type="channel", ts="20.0", text="пропали баллы")
    assert eng.handle_envelope("E-INTAKE", event) == "queued"
    assert poster.reactions == [(_HH_INTAKE, "20.0", "eyes")]
    batch = st.pop_batch("loyalty-intake")
    assert batch[0]["event_id"] == "E-INTAKE" and batch[0]["authority"] == "report"
    assert runner.calls == ["loyalty-intake"]


@pytest.mark.parametrize("channel,decision", [
    (_HH_SITE, "queued"),
    ("CUNKNOWN", "ignored"),
])
def test_plain_site_complaint_reaches_report_only_in_intake(tmp_path, channel, decision):
    eng, st, poster, runner, _ = make_listener(tmp_path)
    event = mention_event(type="message", channel=channel, channel_type="channel",
                          text="У двух вариантов доставки Почтой России разные условия бесплатной доставки.")
    assert eng.handle_envelope("E1", event) == decision
    if decision == "ignored":
        assert not runner.calls and not poster.reactions and not poster.posts
        return
    assert runner.calls == ["loyalty-intake"]
    (request,) = st.pop_batch("loyalty-intake")
    assert request["profile"] == "loyalty-intake"
    assert request["authority"] == "report" and request["investigate"]
    assert request["channel"] == channel and request["thread_ts"] == event["ts"]


def test_intake_toplevel_from_owner_is_queued_as_task(tmp_path):
    eng, st, _poster, _runner, _spy = make_listener(tmp_path)
    event = mention_event(type="message", user=_HH_OWNER, channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="21.0", ts="21.0", text="разберись с баллами")
    assert eng.handle_envelope("E-INTAKE-OWNER", event) == "queued"
    assert st.pop_batch("loyalty-intake")[0]["authority"] == "task"


def test_intake_file_share_with_empty_text_is_queued(tmp_path):
    # A message that is only a file/screenshot still carries a request.
    eng, st, _poster, _runner, _spy = make_listener(tmp_path)
    event = mention_event(type="message", user="USTAFF77", channel=_HH_INTAKE,
                          channel_type="channel", ts="22.0", text="", subtype="file_share")
    assert eng.handle_envelope("E-FILE", event) == "queued"
    assert st.pop_batch("loyalty-intake")[0]["text"] == ""


@pytest.mark.parametrize("subtype", (
    "channel_join", "channel_leave", "message_changed", "message_deleted",
    "bot_message", "channel_topic", "channel_purpose",
))
def test_non_content_subtypes_are_ignored_everywhere(tmp_path, subtype):
    # Lifecycle events never open a turn, in an intake channel or elsewhere.
    eng, _st, poster, runner, _spy = make_listener(tmp_path)
    event = mention_event(type="message", user="USTAFF77", channel=_HH_INTAKE,
                          channel_type="channel", ts="23.0", text="текст", subtype=subtype)
    assert eng.handle_envelope(f"E-{subtype}", event) == "ignored"
    assert poster.posts == [] and poster.reactions == [] and runner.calls == []


def test_intake_plain_then_mention_of_same_message_is_one_turn(tmp_path):
    # The plain intake copy must not swallow the mention of the same message.
    # Note the pre-existing routing asymmetry: a plain channel message maps
    # through [channels] (loyalty-intake), a mention through the app_mention
    # default (general) — the claim keeps it to exactly one turn either way.
    eng, st, poster, runner, _spy = make_listener(tmp_path)
    plain = mention_event(type="message", user="USTAFF77", channel=_HH_INTAKE,
                          channel_type="channel", ts="24.0", text="жалоба")
    mention = {**plain, "type": "app_mention", "text": f"<@{BOT}> жалоба"}
    assert eng.handle_envelope("EV-PLAIN", plain) == "queued"
    assert eng.handle_envelope("EV-MENTION", mention) == "duplicate"
    assert runner.calls == ["loyalty-intake"] and len(poster.reactions) == 1
    assert st.queue_length("loyalty-intake") == 1


def test_intake_mention_then_plain_of_same_message_is_one_turn(tmp_path):
    eng, st, poster, runner, _spy = make_listener(tmp_path)
    plain = mention_event(type="message", user="USTAFF77", channel=_HH_INTAKE,
                          channel_type="channel", ts="25.0", text="жалоба")
    mention = {**plain, "type": "app_mention", "text": f"<@{BOT}> жалоба"}
    assert eng.handle_envelope("EV-MENTION", mention) == "queued"
    assert eng.handle_envelope("EV-PLAIN", plain) == "duplicate"
    # The mention won the claim, so its profile (general) served the turn.
    assert runner.calls == ["general"] and len(poster.reactions) == 1
    assert st.queue_length("general") == 1


def test_intake_channel_follow_up_still_needs_a_bot_thread(tmp_path):
    # A follow-up (not top-level) in the intake channel keeps the old rule:
    # it reaches the model only inside a thread the bot already joined.
    eng, _st, poster, runner, _spy = make_listener(tmp_path)
    event = mention_event(type="message", user="USTAFF77", channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="26.0", ts="27.0", text="а я в чужом треде")
    assert eng.handle_envelope("E-INTAKE-FOLLOW", event) == "not-model"
    assert poster.posts == [] and runner.calls == []


def test_redelivered_event_produces_no_second_reply(tmp_path):
    eng, st, poster, runner, spy = make_listener(tmp_path)
    assert eng.handle_envelope("E1", mention_event()) == "queued"
    assert eng.handle_envelope("E1", mention_event()) == "duplicate"
    assert len(poster.reactions) == 1
    assert runner.calls == ["general"]
    assert st.queue_length("general") == 1


def test_message_then_mention_still_queues_exactly_one_turn(tmp_path):
    # Given Slack delivers the plain message before the app_mention (same channel+ts)
    eng, st, poster, runner, spy = make_listener(tmp_path)
    mention = mention_event(channel=_HH_INTAKE, thread_ts="9.0")
    plain = mention_event(type="message", channel=_HH_INTAKE, channel_type="channel", thread_ts="9.0")
    # When the ineligible copy arrives first
    assert eng.handle_envelope("EV-PLAIN", plain) == "not-model"
    assert eng.handle_envelope("EV-MENTION", mention) == "queued"
    # Then the mention is not swallowed: exactly one turn.
    # Bug caught: claiming (channel, ts) before eligibility made the mention a duplicate.
    assert runner.calls == ["general"]
    assert st.queue_length("general") == 1
    assert len(poster.reactions) == 1


def test_mention_then_message_still_queues_exactly_one_turn(tmp_path):
    # Given the opposite delivery order of the same message
    eng, st, poster, runner, spy = make_listener(tmp_path)
    mention = mention_event(channel=_HH_INTAKE, thread_ts="9.0")
    plain = mention_event(type="message", channel=_HH_INTAKE, channel_type="channel", thread_ts="9.0")
    assert eng.handle_envelope("EV-MENTION", mention) == "queued"
    assert eng.handle_envelope("EV-PLAIN", plain) == "duplicate"
    # Then still one turn.
    # Bug caught: handling both copies would answer the mention twice.
    assert runner.calls == ["general"]
    assert st.queue_length("general") == 1
    assert len(poster.reactions) == 1


def test_owner_follow_up_in_unmapped_channel_uses_the_profile_that_served_the_thread(tmp_path):
    # Given the bot already answered in an unmapped channel under a stored profile
    eng, st, poster, runner, spy = make_listener(tmp_path)
    st.remember_thread("CUNKNOWN", "10.0", "loyalty-intake", trigger_ts="10.0")
    event = mention_event(type="message", user=_HH_OWNER, channel="CUNKNOWN",
                          channel_type="channel", thread_ts="10.0", ts="11.0", text="ну что там?")
    # Then the follow-up is a task turn on that profile, with no mention.
    # Bug caught: classify rejected the channel before the bot-thread follow-up.
    assert eng.handle_envelope("E-FOLLOW", event) == "queued"
    assert runner.calls == ["loyalty-intake"]
    batch = st.pop_batch("loyalty-intake")
    assert batch[0]["authority"] == "task" and batch[0]["thread_ts"] == "10.0"


def test_svetlana_follow_up_in_unmapped_thread_falls_back_to_general(tmp_path):
    # Given the bot is in the thread (replies prove it) but no profile was stored
    eng, st, poster, runner, spy = make_listener(tmp_path)
    poster.thread_messages = {("CUNKNOWN", "10.0"): [{"user": BOT, "text": "ответ", "ts": "10.5"}]}
    event = mention_event(type="message", user=_HH_APPROVER, channel="CUNKNOWN",
                          channel_type="channel", thread_ts="10.0", ts="12.0", text="и дальше?")
    # Then the default profile is general.
    # Bug caught: an unmapped channel dropped Svetlana even after the bot had posted.
    assert eng.handle_envelope("E-SVETA", event) == "queued"
    assert runner.calls == ["general"]
    assert st.pop_batch("general")[0]["authority"] == "task"


def test_other_user_in_unmapped_bot_thread_gets_report_authority(tmp_path):
    # Given the same unmapped thread, a person who is not owner or Svetlana writes
    eng, st, poster, runner, spy = make_listener(tmp_path)
    st.remember_thread("CUNKNOWN", "10.0", "general", trigger_ts="10.0")
    event = mention_event(type="message", user="USTRANGER", channel="CUNKNOWN",
                          channel_type="channel", thread_ts="10.0", ts="11.0", text="я тоже")
    # The remembered bot thread also accepts a read-only report.
    assert eng.handle_envelope("E-OTHER", event) == "queued"
    assert st.pop_batch("general")[0]["authority"] == "report"
    assert runner.calls == ["general"] and len(poster.reactions) == 1


@pytest.mark.parametrize("text, outcome", [
    ("<@U0AGHT3CMGC> посмотри пожалуйста", "not-model"),
    ("<@U0AGHT3CMGC|Светлана> посмотри пожалуйста", "not-model"),
    (f"<@U0AGHT3CMGC> <@{BOT}> посмотрите", "queued"),
    ("спросили у <@U0AGHT3CMGC>, скидка 15%", "queued"),
    ("скидка всё ещё 10%", "queued"),
])
def test_thread_reply_addressed_to_another_person_gets_no_answer(tmp_path, text, outcome):
    # Given a thread the bot already serves, in an intake channel
    eng, st, poster, runner, _ = make_listener(tmp_path)
    st.remember_thread(_HH_INTAKE, "10.0", "loyalty-intake", trigger_ts="10.0")
    event = mention_event(type="message", user="USTAFF", channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="10.0", ts="11.0", text=text)
    # Then only a reply that opens with another person's tag, without ours, stays unanswered.
    assert eng.handle_envelope("E-OTHER-TAG", event) == outcome
    assert bool(runner.calls) is (outcome == "queued")
    assert len(poster.reactions) == (1 if outcome == "queued" else 0)


@pytest.mark.parametrize("extra", [
    {"channel": _HH_INTAKE, "channel_type": "channel", "ts": "11.0"},
    {"channel": "D1", "channel_type": "im", "ts": "11.0", "thread_ts": "10.0"},
])
def test_tag_of_another_person_outside_a_channel_thread_still_reaches_the_bot(tmp_path, extra):
    # Given a new intake message or a DM that opens with a colleague's tag
    eng, st, _poster, runner, _ = make_listener(tmp_path)
    event = mention_event(type="message", user="USTAFF", text="<@U0AGHT3CMGC> просит проверить баллы", **extra)
    # Then it is still a request to the bot.
    assert eng.handle_envelope("E-TOP", event) == "queued"
    assert runner.calls


def test_mention_delivered_as_app_mention_and_message_is_one_turn(tmp_path):
    # Given Slack delivers the same mentioned message twice under two event
    # ids (app_mention, then a plain message with the same channel and ts)
    eng, st, poster, runner, spy = make_listener(tmp_path)
    mention = mention_event(channel=_HH_INTAKE, thread_ts="9.0")
    plain = mention_event(type="message", channel=_HH_INTAKE, channel_type="channel", thread_ts="9.0")
    assert eng.handle_envelope("EV-MENTION", mention) == "queued"
    assert eng.handle_envelope("EV-PLAIN", plain) == "duplicate"
    # Then exactly one ack and one queued turn: the channel+ts claim caught it.
    # Bug caught: without the claim, every mention would get a second answer.
    assert len(poster.reactions) == 1
    assert runner.calls == ["general"]
    assert st.queue_length("general") == 1


def test_own_bot_and_changed_messages_are_ignored(tmp_path):
    for index, event in enumerate((
        mention_event(user=BOT),
        mention_event(bot_id="B1"),
        mention_event(subtype="message_changed"),
        mention_event(subtype="message_deleted"),
        {},
    )):
        eng, _, poster, runner, _ = make_listener(tmp_path / str(index))
        assert eng.handle_envelope("EX", event) == "ignored"
        assert poster.posts == [] and runner.calls == []


def test_service_command_answered_without_model(tmp_path):
    eng, st, poster, runner, spy = make_listener(tmp_path)
    decision = eng.handle_envelope("E5", mention_event(text=f"<@{BOT}> ping"))
    assert decision == "service"
    assert poster.posts[-1][2] == "pong"
    assert runner.calls == [] and st.queue_length("general") == 0


def test_status_answers_from_store_without_model(tmp_path):
    eng, st, poster, runner, spy = make_listener(tmp_path)
    st.enqueue("general", {"event_id": "EPENDING"})
    eng.handle_envelope("E6", mention_event(text=f"<@{BOT}> статус"))
    text = poster.posts[-1][2]
    assert "не открывалась" in text and "1" in text
    assert runner.calls == []


def test_report_author_status_reports_own_open_session(tmp_path):
    eng, st, poster, runner, _ = make_listener(tmp_path)
    st.begin_turn("general", "2026-11-02", "report/U1")
    assert eng.handle_envelope("ESTATUS", mention_event(text=f"<@{BOT}> статус")) == "service"
    assert poster.posts[-1][2].startswith("Сессия на сегодня: открыта. В очереди: 0.")
    assert "Рабочие ходы:" in poster.posts[-1][2]
    assert runner.calls == []


def test_report_author_status_ignores_legacy_and_other_author_sessions(tmp_path):
    eng, st, poster, runner, _ = make_listener(tmp_path)
    st.begin_turn("general", "2026-11-02", "report")
    st.begin_turn("general", "2026-11-02", "report/U1")
    assert eng.handle_envelope("ESTATUS", mention_event(user="U2", text=f"<@{BOT}> статус")) == "service"
    assert poster.posts[-1][2].startswith("Сессия на сегодня: сегодня не открывалась. В очереди: 0.")
    assert "Рабочие ходы:" in poster.posts[-1][2]
    assert runner.calls == []


def test_task_author_status_reports_own_open_session():
    st = store_mod.Store(Path(":memory:"))
    st.begin_turn("general", "2026-11-02", "task")
    poster = FakePoster()
    runner = RunnerSpy()
    eng = listener.Listener(
        routes=ROUTES, bot_user=BOT, owner_id=OWNER, store=st,
        audit=AuditSpy(), poster=poster, turn_runner=runner,
        day=lambda: "2026-11-02",
    )
    event = mention_event(user=OWNER, thread_ts="9.0", text=f"<@{BOT}> статус")
    assert eng.handle_envelope("ESTATUS", event) == "service"
    assert poster.posts[-1][2].startswith("Сессия на сегодня: открыта. В очереди: 0.")
    assert "Рабочие ходы:" in poster.posts[-1][2]
    assert runner.calls == []


def test_audit_records_decisions_without_bodies(tmp_path):
    eng, st, poster, runner, spy = make_listener(tmp_path)
    eng.handle_envelope("E1", mention_event())
    eng.handle_envelope("E1", mention_event())  # redelivery
    eng.handle_envelope("E2", mention_event(ts="12.0", text=f"<@{BOT}> ping"))
    kinds = [kind for kind, _ in spy.records]
    assert kinds == ["routed", "duplicate", "service"]
    routed = spy.records[0][1]
    assert routed["event_id"] == "E1" and routed["profile"] == "general"
    assert "текст" not in str(spy.records) and "как дела" not in str(spy.records)


def test_redelivery_in_a_new_envelope_is_still_one_reply(tmp_path):
    # Finding C9: the platform may wrap the same event in a new envelope; the
    # payload's own event_id is the dedupe key, the envelope id only fallback.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    client = FakeSocketClient()

    # Given a real Socket Mode envelope shape, event_id belongs to payload.
    payload = {"event_id": "EV-9", "event": mention_event()}
    first = SimpleNamespace(type="events_api", envelope_id="ENV-A", payload=payload, retry_attempt=None)
    retry = SimpleNamespace(type="events_api", envelope_id="ENV-B", payload=payload, retry_attempt=1)
    # When the adapter receives a redelivery with a different envelope ID,
    # then it acknowledges both but files the event only once: one inbox row,
    # one queued turn, one ack reaction.
    listener.on_envelope(eng, client, first)
    assert st.inbox_count() == 1  # durable before the ack, still unprocessed
    listener.on_envelope(eng, client, retry)
    assert st.inbox_count() == 1  # the duplicate envelope added nothing
    drain(eng)
    assert client.responses == [{"envelope_id": "ENV-A"}, {"envelope_id": "ENV-B"}]
    assert len(poster.reactions) == 1
    assert st.queue_length("general") == 1


def test_on_envelope_files_the_event_and_acks_it_before_processing(tmp_path):
    # r7-A: the envelope is acknowledged exactly once, right after the ONE
    # local inbox transaction; the queue row and the turn come from the
    # processor afterwards.
    eng, st, poster, runner, _ = make_listener(tmp_path)
    client = FakeSocketClient()
    envelope = SimpleNamespace(type="events_api", envelope_id="ENV-1", retry_attempt=None,
                               payload={"event_id": "EV-1", "event": mention_event()})
    listener.on_envelope(eng, client, envelope)
    assert client.responses == [{"envelope_id": "ENV-1"}]
    assert st.inbox_count() == 1 and st.queue_length("general") == 0
    assert drain(eng) == [("EV-1", "queued")]
    assert st.queue_length("general") == 1
    assert runner.calls == ["general"]


def test_envelope_is_not_acked_when_the_inbox_insert_fails(tmp_path):
    # r7-A: the inbox INSERT is the whole pre-ack work; when it fails, the
    # envelope is not acked — Slack redelivers, and the redelivery (against
    # a healthy db) is filed, acked and queued exactly once.
    eng, st, poster, runner, _ = make_listener(tmp_path)
    client = FakeSocketClient()
    real_dumps = store_mod.json.dumps

    def dead_insert(*args, **kwargs):
        store_mod.json.dumps = real_dumps  # the redelivery finds a healthy DB
        raise sqlite3.OperationalError("cannot file the request")

    envelope = SimpleNamespace(type="events_api", envelope_id="ENV-1", retry_attempt=None,
                               payload={"event_id": "EV-1", "event": mention_event()})
    store_mod.json.dumps = dead_insert
    try:
        listener.on_envelope(eng, client, envelope)
    finally:
        store_mod.json.dumps = real_dumps
    assert client.responses == []  # unacked: Slack will redeliver
    assert st.inbox_count() == 0 and st.queue_length("general") == 0 and runner.calls == []
    listener.on_envelope(eng, client, envelope)  # the redelivery
    assert client.responses == [{"envelope_id": "ENV-1"}]
    drain(eng)
    assert st.queue_length("general") == 1 and runner.calls == ["general"]
    assert len(poster.reactions) == 1  # answered exactly once


def test_envelope_ack_follows_the_inbox_commit_and_precedes_every_slack_call(tmp_path):
    # r7-A, normal path: the envelope ack is sent right after the ONE local
    # inbox transaction and before ANY Slack call (reaction, thread lookup)
    # or turn run — nothing that could miss the 3 s budget runs pre-ack.
    eng, st, poster, runner, _ = make_listener(tmp_path)
    client = FakeSocketClient()
    order = []
    real_put = st.inbox_put

    def put(*args, **kwargs):
        result = real_put(*args, **kwargs)
        order.append("inbox-commit")
        return result

    st.inbox_put = put
    real_ack = client.send_socket_mode_response

    def ack(response):
        order.append("envelope-ack")
        real_ack(response)

    client.send_socket_mode_response = ack
    real_react = poster.add_reaction

    def react(*args, **kwargs):
        order.append("reaction")
        return real_react(*args, **kwargs)

    poster.add_reaction = react
    real_replies = poster.replies

    def replies(*args, **kwargs):
        order.append("replies")
        return real_replies(*args, **kwargs)

    poster.replies = replies

    def run(profile):
        order.append("turn")
        runner(profile)

    eng.turn_runner = run
    envelope = SimpleNamespace(type="events_api", envelope_id="ENV-1", retry_attempt=None,
                               payload={"event_id": "EV-1", "event": mention_event()})
    listener.on_envelope(eng, client, envelope)
    assert order == ["inbox-commit", "envelope-ack"]  # nothing Slack-shaped before the ack
    drain(eng)
    assert order == ["inbox-commit", "envelope-ack", "reaction", "turn"]
    assert st.queue_length("general") == 1


def test_failed_service_reply_is_audited_and_never_retried(tmp_path):
    # r7-A: the service decision is durable before the reply is posted, so a
    # failed post is audited and NOT retried — the claims stay, the
    # redelivery answers "duplicate", and no second turn or post happens.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    poster.fail_on_text = "pong"
    assert eng.handle_envelope("EP", mention_event(text=f"<@{BOT}> ping")) == "service"
    assert any(kind == "post-failed" for kind, _ in spy.records)
    assert st.message_claimed("COTHER", "10.0") is True  # the decision is durable
    # Then every later copy of the same message is a duplicate with no post.
    assert eng.handle_envelope("EP", mention_event(text=f"<@{BOT}> ping")) == "duplicate"
    assert eng.handle_envelope("E-OTHER", mention_event(text=f"<@{BOT}> ping")) == "duplicate"
    assert [text for _channel, _ts, text, _style in poster.posts].count("pong") == 0
    assert runner.calls == [] and st.queue_length("general") == 0


def test_failed_service_reply_still_acks_the_envelope(tmp_path):
    # r7-A: the ack covers the inbox row, not the reply: the envelope is
    # acked even when the service post fails (the answer is a local status
    # line; the failure is audited, not retried), and the redelivery is a
    # deduped no-op that never posts a second answer.
    eng, st, poster, runner, _ = make_listener(tmp_path)
    client = FakeSocketClient()
    poster.fail_on_text = "pong"
    envelope = SimpleNamespace(type="events_api", envelope_id="ENV-P", retry_attempt=None,
                               payload={"event_id": "EV-P", "event": mention_event(text=f"<@{BOT}> ping")})
    listener.on_envelope(eng, client, envelope)
    assert client.responses == [{"envelope_id": "ENV-P"}]  # durable, hence acked
    drain(eng)
    poster.fail_on_text = None
    listener.on_envelope(eng, client, envelope)  # the redelivery
    assert client.responses == [{"envelope_id": "ENV-P"}, {"envelope_id": "ENV-P"}]
    drain(eng)
    assert [text for _channel, _ts, text, _style in poster.posts].count("pong") == 0
    assert runner.calls == []  # a service reply never runs the model


def test_socket_fake_rejects_request_and_invalid_response():
    client = FakeSocketClient()
    with pytest.raises(TypeError):
        client.send_socket_mode_response(SimpleNamespace(envelope_id="ENV-1"))
    with pytest.raises(TypeError):
        client.send_socket_mode_response({"envelope_id": "ENV-1", "unexpected": True})
    client.send_socket_mode_response(SimpleNamespace(to_dict=lambda: {"envelope_id": "ENV-1"}))
    assert client.responses == [{"envelope_id": "ENV-1"}]


def test_overlong_message_is_capped_with_a_visible_marker(tmp_path):
    # Finding C15: an incoming message is capped before queue/cache/prompt.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    huge = "Г" * 9000
    assert eng.handle_envelope("E1", mention_event(text=huge)) == "queued"
    payload = st.pop_batch("general")[0]
    assert len(payload["text"]) == 4000
    assert payload["text"].endswith("…обрезано")


def test_a_second_copy_of_a_pending_row_never_creates_a_second_turn(tmp_path):
    # r7-A: a queue write that died mid-transaction leaves the row pending
    # in the inbox, and the (channel, ts) unique index holds the message's
    # slot: a later event id for the same message is filed as a duplicate of
    # the pending row, and the restart produces exactly one turn.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    real_dumps = store_mod.json.dumps
    seen = []

    def dead_mid_outcome(*args, **kwargs):
        seen.append(1)
        if len(seen) == 2:
            store_mod.json.dumps = real_dumps
            raise SystemExit("the listener died inside the outcome transaction")
        return real_dumps(*args, **kwargs)

    store_mod.json.dumps = dead_mid_outcome
    try:
        with pytest.raises(SystemExit):
            eng.handle_envelope("E1", mention_event())
    finally:
        store_mod.json.dumps = real_dumps
    # Then the pending row owns the message: the second copy changes nothing
    # and answers "retrying" (r8) - the row is durable but NOT settled yet,
    # so a catch-up caller must keep its cursor behind it.
    assert eng.handle_envelope("E2", mention_event()) == "retrying"
    assert st.inbox_count() == 1
    # And the restart still produces exactly one turn for the message.
    assert eng.process_one() == ("E1", "queued")
    assert eng.handle_envelope("E1", mention_event()) == "duplicate"
    assert st.queue_length("general") == 1
    assert runner.calls == ["general"]
    assert len(poster.reactions) == 1


def test_status_shows_failed_requests(tmp_path):
    # P2: a request dropped after its attempts ran out must be visible in
    # status, so the owner can see that something did not get an answer.
    eng, st, poster, runner, _ = make_listener(tmp_path)
    st.record_failed_request("general", "E-DEAD", "turn-failed", now="2026-11-02")
    assert eng.handle_envelope("ESTATUS", mention_event(text=f"<@{BOT}> статус")) == "service"
    assert "Неудачных запросов: 1" in poster.posts[-1][2]
    assert "E-DEAD" not in poster.posts[-1][2]  # counts only, never an id in the reply


# --- the durable inbox (r7-A) ---------------------------------------------


def test_live_envelope_and_catchup_copy_are_one_row_and_one_turn(tmp_path):
    # Given the same message arrives live and then through the catch-up scan
    eng, st, poster, runner, _ = make_listener(tmp_path)
    event = mention_event(channel=_HH_INTAKE, ts="30.0", user="USTAFF77",
                          type="message", channel_type="channel", text="жалоба")
    # When the live envelope is filed and processed, Then the catch-up copy of
    # the same (channel, ts) never adds a second row or a second turn.
    assert eng.handle_envelope("EV-LIVE", event) == "queued"
    assert st.inbox_count() == 0  # decided: no longer pending
    assert eng.handle_envelope(f"catchup:{_HH_INTAKE}:30.0", event) == "duplicate"
    assert st.inbox_count() == 0
    assert st.queue_length("loyalty-intake") == 1
    assert runner.calls == ["loyalty-intake"] and len(poster.reactions) == 1
    # And while the live row is still pending, the catch-up copy is equally one.
    eng2, st2, _p2, runner2, _s2 = make_listener(tmp_path / "again")
    event2 = mention_event(channel=_HH_INTAKE, ts="31.0", user="USTAFF77",
                           type="message", channel_type="channel", text="ещё")
    st2.inbox_put("EV-PENDING", event2, now=1.0)
    # r8: the catch-up copy of a message whose row is still PENDING answers
    # "retrying", not "duplicate" - not settled, so the catch-up cursor must
    # stay behind it (the row itself is the durable request).
    assert eng2.handle_envelope(f"catchup:{_HH_INTAKE}:31.0", event2) == "retrying"
    assert st2.inbox_count() == 1  # the pending row itself, nothing added
    assert drain(eng2) == [("EV-PENDING", "queued")]
    assert st2.queue_length("loyalty-intake") == 1


def test_admission_raising_three_times_moves_the_row_to_failed_requests(tmp_path):
    # Given admission keeps failing for one row (injected: the thread lookup
    # raises a non-SlackError), When it is processed three times, Then the
    # row leaves the inbox for failed_requests (no text) and is visible in
    # `status`.
    eng, st, poster, runner, spy = make_listener(tmp_path)

    def broken_replies(*_args, **_kwargs):
        raise RuntimeError("thread lookup exploded")

    poster.replies = broken_replies
    event = mention_event(type="message", user=_HH_OWNER, channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="40.0", ts="41.0", text="в треде")
    assert eng.handle_envelope("E-POISON", event) == "retrying"
    assert st.inbox_count() == 1 and st.queue_length("loyalty-intake") == 0
    assert eng.process_one() == ("E-POISON", "retrying")  # the worker's retry pass
    assert st.inbox_count() == 1
    assert eng.process_one() == ("E-POISON", "failed")  # the third attempt drops it
    # Then the row is gone and recorded: counts only, no message text.
    assert st.inbox_count() == 0
    assert st.failed_request_count("loyalty-intake") == 1
    assert any(kind == "inbox-failed" for kind, _ in spy.records)
    assert "в треде" not in str(spy.records)
    assert runner.calls == []


def test_startup_drains_leftover_inbox_rows(tmp_path):
    # Given a stopped listener left a decided-nothing row in the inbox, When
    # the next start runs the worker loop, Then the leftover is admitted and
    # answered exactly once without any new envelope.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    st.inbox_put("EV-LEFT", mention_event(), now=1.0)
    assert st.queue_length("general") == 0
    eng.start_processor()
    try:
        deadline = time.monotonic() + 5.0
        # The queue row commits before the post-commit work runs: wait for the
        # whole finish (the turn run is its last step), not just the row.
        while (st.queue_length("general") == 0 or not runner.calls) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert st.queue_length("general") == 1
        assert runner.calls == ["general"]
        assert len(poster.reactions) == 1
        assert st.inbox_count() == 0
    finally:
        eng.stop_processor()
    assert eng.handle_envelope("EV-LEFT", mention_event()) == "duplicate"


def test_a_poison_row_holds_younger_rows_back_without_losing_them(tmp_path):
    # Given the oldest inbox row keeps failing admission, When a younger
    # catch-up copy is submitted behind it, Then the answer is "retrying"
    # (not settled: the catch-up watermark stays) and the younger row stays
    # durable in the inbox until the poison row is dropped — never lost,
    # never processed twice.
    eng, st, poster, runner, _ = make_listener(tmp_path)

    def broken_replies(*_args, **_kwargs):
        raise RuntimeError("thread lookup exploded")

    st.inbox_put("E-POISON", mention_event(type="message", user=_HH_OWNER,
                                      channel=_HH_INTAKE, channel_type="channel",
                                      thread_ts="1.0", ts="1.1", text="в треде"), now=1.0)
    poster.replies = broken_replies
    younger = mention_event(ts="2.0", type="message", channel=_HH_INTAKE,
                            channel_type="channel", user="USTAFF77", text="жалоба")
    assert eng.handle_envelope(f"catchup:{_HH_INTAKE}:2.0", younger) == "retrying"
    assert st.inbox_count() == 2  # both durable: the poison row and the younger one
    assert st.queue_length("loyalty-intake") == 0
    # When the poison row exhausts its attempts, the younger one is queued.
    eng.process_one()  # attempt 2 for the poison row
    poster.replies = None  # the transient failure recovers
    assert eng.process_one() == ("E-POISON", "failed")  # attempt 3: dropped
    assert st.failed_request_count("loyalty-intake") == 1
    assert eng.process_one() == (f"catchup:{_HH_INTAKE}:2.0", "queued")
    assert st.inbox_count() == 0 and st.queue_length("loyalty-intake") == 1


# --- the mention/plain copy split, the live cursor rule, retries (r8) ------


def test_a_pending_plain_row_never_swallows_the_mention_copy(tmp_path):
    # r8 P1: Slack delivers ONE mentioned message as two envelopes (a plain
    # `message` copy and an `app_mention`). When both are filed before the
    # worker drains them, the old (channel, ts) inbox key made the mention a
    # "duplicate" of the pending plain row — and with the plain copy decided
    # ignored outside intake, the mention was lost for good. The key now
    # includes the event kind; the admission-level channel+ts claim keeps
    # the message to exactly one turn.
    eng, st, poster, runner, _spy = make_listener(tmp_path)
    plain = mention_event(type="message", user="USTAFF77", channel="COTHER",
                          channel_type="channel", text="глянь на баллы")
    mention = {**plain, "type": "app_mention", "text": f"<@{BOT}> глянь на баллы"}
    # Given both copies are durable before any processing runs.
    assert eng.receive("EV-PLAIN", plain) == "inboxed"
    assert eng.receive("EV-MENTION", mention) == "inboxed"
    # When the worker drains them, Then the mention copy is the one turn and
    # the plain copy is decided: one queue row, one ack, nothing lost.
    decisions = dict(drain(eng))
    assert decisions["EV-PLAIN"] == "ignored"
    assert decisions["EV-MENTION"] == "queued"
    assert st.queue_length("general") == 1
    assert runner.calls == ["general"] and len(poster.reactions) == 1


def test_a_pending_mention_then_plain_copy_is_still_one_turn(tmp_path):
    # The opposite filing order: the mention row wins, and the plain copy of
    # the same message settles as a duplicate through the channel+ts claim.
    eng, st, poster, runner, _spy = make_listener(tmp_path)
    plain = mention_event(type="message", user="USTAFF77", channel="COTHER",
                          channel_type="channel", text="глянь на баллы")
    mention = {**plain, "type": "app_mention", "text": f"<@{BOT}> глянь на баллы"}
    assert eng.receive("EV-MENTION", mention) == "inboxed"
    assert eng.receive("EV-PLAIN", plain) == "inboxed"
    decisions = dict(drain(eng))
    assert decisions["EV-MENTION"] == "queued"
    assert decisions["EV-PLAIN"] == "ignored"  # unmapped channel: decided, nothing claimed
    assert st.queue_length("general") == 1 and len(poster.reactions) == 1


def test_a_decided_plain_copy_then_a_late_mention_is_one_turn(tmp_path):
    # The order that always worked, kept as a guard: a plain copy decided
    # (and deleted) first claims nothing, so the mention copy arriving later
    # still opens exactly one turn.
    eng, st, poster, runner, _spy = make_listener(tmp_path)
    plain = mention_event(type="message", user="USTAFF77", channel="COTHER",
                          channel_type="channel", text="глянь на баллы")
    mention = {**plain, "type": "app_mention", "text": f"<@{BOT}> глянь на баллы"}
    assert eng.handle_envelope("EV-PLAIN", plain) == "ignored"
    assert eng.handle_envelope("EV-MENTION", mention) == "queued"
    assert st.queue_length("general") == 1 and runner.calls == ["general"]
    assert len(poster.reactions) == 1


def test_a_catchup_mention_copy_is_never_blocked_by_a_pending_plain_row(tmp_path):
    # r8: the catch-up classifies a history message containing the bot's
    # mention as `mention`, so its copy dedups against a live app_mention
    # row of the same message — never against a pending plain row.
    eng, st, poster, runner, _spy = make_listener(tmp_path)
    st.remember_thread("CUNKNOWN", "10.0", "general", trigger_ts="9.0")
    plain = {"type": "message", "channel": "CUNKNOWN", "channel_type": "channel",
             "ts": "11.0", "user": "USTRANGER", "thread_ts": "10.0", "text": "глянь"}
    mention = {**plain, "text": f"<@{BOT}> глянь"}
    assert eng.receive("EV-PLAIN", plain) == "inboxed"
    assert eng.receive("catchup:CUNKNOWN:11.0", mention) == "inboxed"
    assert eng.receive("EV-MENTION", {**mention, "type": "app_mention"}) == "duplicate"
    decisions = dict(drain(eng))
    assert decisions["EV-PLAIN"] == "queued"
    assert decisions["catchup:CUNKNOWN:11.0"] == "duplicate"
    assert st.queue_length("general") == 1 and len(poster.reactions) == 1


def test_live_plain_reply_older_than_the_threads_trigger_is_not_a_request(tmp_path):
    # r8 P1: a late-delivered plain reply whose ts is OLDER than the served
    # thread's trigger (its durable reply cursor) is not a request — the
    # rule catch-up already applied; the live path used to queue it.
    eng, st, poster, runner, _spy = make_listener(tmp_path)
    st.remember_thread(_HH_INTAKE, "10.0", "loyalty-intake", trigger_ts="12.0")
    late = mention_event(type="message", user="USTAFF77", channel=_HH_INTAKE,
                         channel_type="channel", thread_ts="10.0", ts="11.0",
                         text="опоздавший ответ")
    assert eng.handle_envelope("EV-LATE", late) == "not-model"
    assert st.queue_length("loyalty-intake") == 0 and runner.calls == []
    # A reply newer than the trigger is still a request, as before.
    fresh = mention_event(type="message", user="USTAFF77", channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="10.0", ts="13.0",
                          text="свежий ответ")
    assert eng.handle_envelope("EV-FRESH", fresh) == "queued"
    assert st.queue_length("loyalty-intake") == 1 and runner.calls == ["loyalty-intake"]


def test_ratelimited_thread_lookup_keeps_the_row_for_a_retry(tmp_path):
    # r8 P1: a transient Slack error while checking whether the bot takes
    # part in an unregistered thread used to turn into `ignored` and delete
    # the inbox row — the request was lost. Only the gone-thread codes are a
    # decision; every other SlackError raises, so the row keeps its place
    # with attempts+1 and the existing retry/failed_requests path applies.
    eng, st, poster, runner, _spy = make_listener(tmp_path)

    def ratelimited(*_args, **_kwargs):
        raise listener.SlackError(code="ratelimited")

    poster.replies = ratelimited
    event = mention_event(type="message", user=_HH_OWNER, channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="50.0", ts="51.0", text="в треде")
    assert eng.handle_envelope("E-RL", event) == "retrying"
    assert st.inbox_count() == 1 and st.queue_length("loyalty-intake") == 0
    assert st.inbox_next()[2] == 1  # one attempt already counted
    # When Slack recovers, the row is decided exactly once.
    poster.replies = lambda *_args, **_kwargs: ([{"user": BOT, "text": "ответ", "ts": "50.5"}], None)
    assert eng.process_one() == ("E-RL", "queued")
    assert st.queue_length("loyalty-intake") == 1 and st.inbox_count() == 0


def test_gone_thread_codes_still_decide_the_row(tmp_path):
    # thread_not_found and its kin mean the thread is gone for good: that IS
    # a decision (not a bot thread), the row settles and never retries.
    eng, st, poster, runner, _spy = make_listener(tmp_path)

    def gone(*_args, **_kwargs):
        raise listener.SlackError(code="thread_not_found")

    poster.replies = gone
    event = mention_event(type="message", user=_HH_OWNER, channel=_HH_INTAKE,
                          channel_type="channel", thread_ts="50.0", ts="51.0", text="в треде")
    assert eng.handle_envelope("E-GONE", event) == "not-model"
    assert st.inbox_count() == 0 and st.queue_length("loyalty-intake") == 0


def test_failed_row_of_a_served_unmapped_thread_counts_under_the_threads_profile(tmp_path):
    # r8 P1: a row from a served thread in a channel outside the route map
    # used to land in failed_requests under profile "unknown" — invisible in
    # every profile's `status`. It inherits the thread's recorded profile.
    eng, st, poster, runner, _spy = make_listener(tmp_path)
    st.remember_thread("CUNKNOWN", "10.0", "loyalty-intake", trigger_ts="9.0")

    def broken_match(*_args, **_kwargs):
        raise RuntimeError("admission exploded")

    real_match = commands.match_service
    commands.match_service = broken_match
    try:
        event = mention_event(type="message", user="USTAFF77", channel="CUNKNOWN",
                              channel_type="channel", thread_ts="10.0", ts="11.0",
                              text="помогите")
        assert eng.handle_envelope("E-UNMAPPED", event) == "retrying"
        eng.process_one()  # attempt 2
        assert eng.process_one() == ("E-UNMAPPED", "failed")  # attempt 3: dropped
    finally:
        commands.match_service = real_match
    assert st.failed_request_count("loyalty-intake") == 1
    assert st.failed_request_count("unknown") == 0


def test_failed_lookup_in_an_unregistered_unmapped_thread_counts_under_the_default(tmp_path):
    # r8 review: the bot serves a thread Slack knows but the store has not
    # registered yet (the registration IS the lookup that keeps failing).
    # Such a row would have queued under the routes' default profile, so
    # its failure must land there - not under "unknown", invisible in every
    # profile's `status`.
    eng, st, poster, runner, _spy = make_listener(tmp_path)

    def ratelimited(*_args, **_kwargs):
        raise listener.SlackError(code="ratelimited")

    poster.replies = ratelimited
    event = mention_event(type="message", user="USTAFF77", channel="CUNKNOWN",
                          channel_type="channel", thread_ts="70.0", ts="71.0", text="помогите")
    assert eng.handle_envelope("E-UNREG", event) == "retrying"
    eng.process_one()  # attempt 2
    assert eng.process_one() == ("E-UNREG", "failed")  # attempt 3: dropped
    assert st.failed_request_count("general") == 1  # the default profile, as _decide would
    assert st.failed_request_count("unknown") == 0


def test_a_cursor_advance_never_kills_a_pending_live_connector_row(tmp_path):
    # r8 review + PR-1a: a connector reply (bot_id) may sit pending as a
    # live row (history never files bot records), and the catch-up walk may
    # advance the thread's reply_cursor past its ts while it is pending.
    # The admission decision itself must still run and decide the row on
    # the immutable trigger rule — which since PR-1a means IGNORED: a
    # connector post never becomes a request, whichever way the cursor
    # moved. Nothing is queued, nothing answered.
    routes = {**ROUTES, "relay": {"apps": ["BRELAY"]}}
    st = store_mod.Store(tmp_path / "state.db")
    poster = FakePoster()
    runner = RunnerSpy()
    eng = listener.Listener(
        routes=routes, bot_user=BOT, owner_id=OWNER, store=st,
        audit=AuditSpy(), poster=poster, turn_runner=runner,
        day=lambda: "2026-11-02", now=lambda: 1000.0,
    )
    root, trigger, relay_ts, bot_ts, newer = "10.0", "11.0", "12.0", "13.0", "14.0"
    st.remember_thread(_HH_INTAKE, root, "loyalty-intake", now=999.0, trigger_ts=trigger)
    relay_event = {"type": "message", "channel": _HH_INTAKE, "channel_type": "channel",
                   "ts": relay_ts, "user": "URELAY", "bot_id": "BRELAY",
                   "thread_ts": root, "text": "жалоба из релея"}
    assert eng.receive("EV-RELAY", relay_event) == "inboxed"  # pending live row
    poster.thread_messages[(_HH_INTAKE, root)] = [
        relay_event,
        {"ts": bot_ts, "user": BOT, "thread_ts": root, "text": "ответ"},
        {"ts": newer, "user": BOT, "thread_ts": root, "text": "ещё ответ"},
    ]
    # The catch-up walk of the served thread: the relay record is not a
    # candidate (bot history rule), and the bot replies are skipped; the
    # cursor advances past them — far beyond the pending row's ts.
    def windowed_replies(channel, thread_ts, limit, cursor=None, oldest=None, latest=None):
        from tools.hh.catchup import _micro

        messages = poster.thread_messages.get((channel, thread_ts), [])
        if oldest is not None or latest is not None:
            lo, hi = _micro(oldest), _micro(latest)
            messages = [m for m in messages
                        if (lo is None or (_micro(m.get("ts")) or lo) > lo)
                        and (hi is None or (_micro(m.get("ts")) or hi) <= hi)]
        return messages[:limit], None

    poster.replies = windowed_replies
    poster.history = lambda *_args, **_kwargs: ([], None)
    from tools.hh import catchup as catchup_mod

    catch = catchup_mod.CatchUp(
        store=st, audit=AuditSpy(), poster=poster, routes=ROUTES,
        handle=eng.handle_envelope, bot_user=BOT, now=lambda: 1000.0,
    )
    catch.run_pass()
    from tools.hh.catchup import _micro

    assert _micro(st.thread_reply_cursor(_HH_INTAKE, root)) == _micro(newer)  # moved past the row
    # Then the worker decides the pending connector row: IGNORED before
    # triage — the moved cursor (14.0) changed nothing, and no queue row,
    # no ack and no answer exist for a connector post.
    assert eng.process_one() == ("EV-RELAY", "ignored")
    assert st.pop_batch("loyalty-intake") == []
    assert poster.posts == [] and poster.reactions == []
    assert runner.calls == []
