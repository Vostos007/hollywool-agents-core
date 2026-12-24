"""Cashier-visible replies, distinct from private technical notifications."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import re
import sqlite3

import pytest
from test_hh_listener import ROUTES, make_listener, mention_event
from test_hh_sayd import FakePoster as SayPoster
from test_hh_turns import event, make

from tools.hh import hh_say, roles, route, sayd, slack_ops, store, turns
from tools.hh.turns import PROMPT_DIR

INTAKE = _HH_INTAKE
SITE_INTAKE = _HH_SITE
SITE_PROMPT = PROMPT_DIR / 'site-intake.md'


@pytest.mark.parametrize('complaint', ['в кассе не отображаются баллы', 'не начислились баллы за чек',
                                       'касса пишет: нужно настроить скидки', 'почему списали баллы?',
                                       'Начисление баллов не работает'])
def test_given_intake_complaint_when_received_then_investigation_without_action_notice(tmp_path, complaint):
    """Reports of a failure, even with action stems, are not requests to change records."""
    eng, store, poster, runner, audit = make_listener(tmp_path)
    event = mention_event(type='message', channel=INTAKE, text=complaint)
    assert eng.handle_envelope('E1', event) == 'queued'
    assert poster.posts == [] and runner.calls == ['loyalty-intake']
    request = store.pop_batch('loyalty-intake')[0]
    assert request['authority'] == 'report' and request['investigate']
    assert not any(kind in {'action-notice', 'notice-failed'} for kind, _ in audit.records)


class Box:
    """Coordinator-inbox test double for sayd alerts (17.12.2026)."""

    def __init__(self):
        self.records = []

    def submit(self, key, title, body):
        self.records.append((key, title, list(body)))
        return True


def test_given_explicit_points_request_in_intake_when_received_then_read_only_investigation(tmp_path):
    eng, store, poster, runner, audit = make_listener(tmp_path)
    event = mention_event(type='message', channel=INTAKE, text='начислите баллы')
    assert eng.handle_envelope('E1', event) == 'queued'
    (request,) = store.pop_batch('loyalty-intake')
    assert request['authority'] == 'report' and request['investigate']
    assert runner.calls == ['loyalty-intake']
    assert not poster.posts and not poster.private
    assert not any(kind in {'action-notice', 'notice-failed'} for kind, _ in audit.records)

    store.open_turn('t', request['profile'], [[INTAKE, event['ts'], event['user']]], authority=request['authority'])
    proposal = ['propose-adjust', '--customer', '11111111-2222-3333-4444-555555555555',
                '--points', '50', '--reason', 'error-fix']
    assert sayd.handle_ops(store, None, 't', {'ops_argv': proposal}) == {'ok': False, 'error': 'authority'}


def test_given_explicit_points_request_when_received_then_private_notice_and_one_staff_line(tmp_path):
    """Only the approver sees the private notice (17.12.2026: never the owner);
    no model/points action runs."""
    eng, store, poster, runner, _ = make_listener(tmp_path)
    event = mention_event(text='<@UBOT> Пожалуйста, начислите 50 баллов')
    assert eng.handle_envelope('E1', event) == 'action-notice'
    assert eng.handle_envelope('E2', event) == 'duplicate'
    assert [entry[2] for entry in poster.posts] == ['Передал Светлане, она решит. Вам ничего делать не надо.']
    assert {channel for channel, _ in poster.private} == {f'D:{roles.DEFAULT_APPROVER_ID}'}
    for recipient, text in poster.private:
        assert f'<@{recipient[2:]}>' in text and 'slack.com/archives/' in text
        assert roles.DEFAULT_OWNER_ID not in text
    assert runner.calls == [] and store.queue_length('general') == 0


def test_given_partial_slack_failure_when_handoff_retries_then_no_ack_until_notice_receives(tmp_path, monkeypatch):
    """The inbox keeps an explicit request pending until the private notice succeeds."""
    eng, store, poster, runner, _ = make_listener(tmp_path)
    send = poster.post

    def fail_approver(channel, text, **kwargs):
        if channel == f'D:{roles.DEFAULT_APPROVER_ID}':
            raise slack_ops.SlackError()
        return send(channel, text, **kwargs)

    monkeypatch.setattr(poster, 'post', fail_approver)
    event = mention_event(text='<@UBOT> Начислите 50 баллов')
    assert eng.handle_envelope('E1', event) == 'retrying'
    assert store.inbox_count() == 1 and not poster.posts
    monkeypatch.setattr(poster, 'post', send)
    assert eng.process_one() == ('E1', 'action-notice')
    assert store.inbox_count() == 0 and not runner.calls
    assert len(poster.posts) == 1 and len(poster.private) == 1


def test_given_approver_dm_unavailable_when_handoff_exhausts_then_it_fails_honestly(tmp_path, monkeypatch):
    """The approver DM failing exhausts the retries and records the miss —
    there is no owner fallback (17.12.2026), nothing is hidden."""
    eng, store, poster, _, audit = make_listener(tmp_path)
    send = poster.post

    def fail_approver(channel, text, **kwargs):
        if channel == f'D:{roles.DEFAULT_APPROVER_ID}':
            raise slack_ops.SlackError()
        return send(channel, text, **kwargs)

    monkeypatch.setattr(poster, 'post', fail_approver)
    event = mention_event(text='<@UBOT> Спишите баллы')
    assert eng.handle_envelope('E1', event) == 'retrying'
    assert eng.process_one() == ('E1', 'retrying')
    assert eng.process_one() == ('E1', 'failed')
    assert not poster.posts and not poster.private
    assert store.failed_request_count('general') == 1
    assert any(fields['missing'] == ['approver'] and fields['ts'] == event['ts']
               for kind, fields in audit.records if kind == 'notice-failed')


def test_given_failed_thread_post_when_turn_closes_then_retry_records_inbox(tmp_path, monkeypatch):
    """The ops alert survives a closed turn without repeating the cashier post;
    it lands in the coordinator inbox (17.12.2026), never an owner DM."""
    _, store, poster, _, _ = make_listener(tmp_path)
    box = Box()
    store.open_turn('t', 'general', [[INTAKE, '1234567890.010000', 'U1']], authority='report')
    send = poster.post

    def fail(*_args, **_kwargs):
        raise slack_ops.SlackError()

    monkeypatch.setattr(poster, 'post', fail)
    request = {'turn_id': 't', 'ops_argv': ['till-health']}
    assert sayd.handle_request(store, poster, roles.DEFAULT_OWNER_ID, lambda _: {}, request,
                               inbox=box)['staff_notified']
    store.close_turn('t')
    monkeypatch.setattr(poster, 'post', send)
    for _ in range(2):
        sayd.retry_ops_owner_alerts(store, poster, inbox=box)
    assert len(poster.posts) == 1 and poster.private == []
    assert len(box.records) == 1
    key, title, body = box.records[0]
    assert 'till-health' in title and 'not-configured' in title


def test_given_owner_notice_retry_exhausted_when_turn_closes_no_complaint_is_retained(tmp_path):
    st = store.Store(tmp_path / "state.db")
    st.open_turn("T", "general", [[INTAKE, "1234567890.010000", "U1"]],
                 authority="report", complaint="Списались баллы по 00001H_")
    fields = [INTAKE, "1234567890.010000", "site-order", "site-order-unavailable"]
    st.queue_ops_owner_alert("T", fields, 2)
    assert st.take_ops_owner_alert("T", 2) == [*fields, "Списались баллы по 00001H_"]
    assert st.take_ops_owner_alert("T", 2) == [*fields, "Списались баллы по 00001H_"]
    st.queue_ops_owner_alert("T", fields, 2)
    with sqlite3.connect(tmp_path / "state.db") as db:
        assert db.execute("SELECT ops_owner_alert, complaint FROM turn_targets WHERE turn_id = 'T'").fetchone() == (None, "")
    st.close_turn("T")


def test_given_failed_thread_post_when_ops_fail_then_the_inbox_still_gets_the_detail(tmp_path):
    """Failure to post to staff must not prevent the coordinator-inbox record."""
    _, store, poster, _, _ = make_listener(tmp_path)
    box = Box()
    poster.fail_on_text = 'Проверяю'
    store.open_turn('t', 'general', [[INTAKE, '1234567890.010000', 'U1']], authority='report')
    request = {'turn_id': 't', 'ops_argv': ['till-health']}
    for _ in range(2):
        out = sayd.handle_request(store, poster, roles.DEFAULT_OWNER_ID, lambda _: {}, request,
                                  inbox=box)
        assert out['error'] == 'not-configured' and not out.get('staff_notified')
    assert poster.private == []
    assert len(box.records) == 1 and 'not-configured' in box.records[0][1]


def test_given_ops_outage_when_staff_check_fails_then_plain_thread_once_and_inbox_detail(tmp_path):
    """No result text, argument values, or staff-provided recipient enters the
    inbox record; the owner is never mentioned and never DM'd."""
    _, store, poster, _, audit = make_listener(tmp_path)
    box = Box()
    store.open_turn('t', 'general', [[INTAKE, '1234567890.010000', 'U1']], authority='report')
    request = {'turn_id': 't', 'ops_argv': ['customer', '--phone', '89161234567']}
    for _ in range(2):
        out = sayd.handle_request(store, poster, roles.DEFAULT_OWNER_ID, lambda _: {}, request,
                                  audit=audit, inbox=box)
        assert out['error'] == 'not-configured'
    assert [entry[2] for entry in poster.posts] == ['Проверяю, ответ будет здесь.']
    assert poster.private == []
    assert len(box.records) == 1
    _key, title, body = box.records[0]
    joined = title + "\n".join(body)
    assert 'not-configured' in joined and 'customer' in joined
    assert '89161234567' not in joined and roles.DEFAULT_OWNER_ID not in joined
    assert [fields['reason'] for kind, fields in audit.records if kind == 'ops-refused'] == ['not-configured'] * 2


def _site_watch_row(st, channel, trigger_ts):
    rows = [row for row in st.watch_queue_items() if row["channel"] == channel and row["ts"] == trigger_ts]
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize("channel,config,uses_digest", [
    (SITE_INTAKE, ROUTES, True),
    (INTAKE, ROUTES, False),
    (SITE_INTAKE, {"intake": {"channels": [SITE_INTAKE, "broken"]}}, False),
])
def test_given_site_handoff_when_posted_then_digest_queue_and_no_owner_mention(
    tmp_path, channel, config, uses_digest,
):
    thread_ts = "1234567890.010000"
    _, st, _, _, audit = make_listener(tmp_path)
    st.open_turn("T", "loyalty-intake", [[channel, thread_ts, "U1"]], authority="report", trigger_ts=thread_ts)
    poster = SayPoster()
    case = "У двух вариантов доставки Почтой России разные условия бесплатной доставки."
    request, _ = hh_say.build_request(
        ["--slot", "1", sayd.OPS_STAFF_TEXT, case], "",
        {"HH_TURN_ID": "T", "HH_SAY_SOCKET": "fake.sock"},
    )
    routes = {**config, "roles": {**ROUTES["roles"], "owner": "U1234567"}}
    result = sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {}, request, routes=routes, audit=audit)
    assert result == {"ok": True}
    assert len(poster.posts) == 1
    assert "<@" not in poster.posts[0][2]
    if uses_digest:
        assert poster.posts[0][2] == sayd.SITE_QUEUED_ACK
        row = _site_watch_row(st, channel, thread_ts)
        assert row["who"] == "U1" and row["route"] == "owner" and row["urgency"] == "later"
        assert case in row["summary"]
        assert row["permalink"] == roles.message_link(channel, thread_ts)
        assert any(kind == "site-handoff-queued" for kind, _ in audit.records)
    else:
        assert poster.posts[0][:3] == (channel, thread_ts, f"{sayd.OPS_STAFF_TEXT}\n\n{case}")
        assert st.watch_queue_items() == []
    assert poster.dms == []


@pytest.mark.parametrize("ops_first", [True, False])
def test_site_handoff_and_failed_loyalty_check_share_one_staff_status(tmp_path, ops_first):
    _, st, _, _, _ = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    st.open_turn("T", "loyalty-intake", [[SITE_INTAKE, thread_ts, "U1"]], authority="report", trigger_ts=thread_ts)

    class Poster(SayPoster):
        def post_thread(self, channel, thread_ts, text):
            return self.post(channel, text, thread_ts=thread_ts)

    poster = Poster()
    site_case = "На сайте не видно баллов за заказ."
    checking = sayd.OPS_STAFF_TEXT
    handoff = {"text": f"{checking}\n\n{site_case}"}
    failed_ops = {"ops_argv": ["till-health"]}
    for request in ([failed_ops, handoff] if ops_first else [handoff, failed_ops]):
        sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                            {**request, "turn_id": "T"}, routes=ROUTES)

    replies = [text for channel, ts, text, _ in poster.posts if (channel, ts) == (SITE_INTAKE, thread_ts)]
    assert sum(checking in text for text in replies) == (1 if ops_first else 0)
    assert sum(text == sayd.SITE_QUEUED_ACK for text in replies) == 1
    assert not any("<@" in text for text in replies)
    assert _site_watch_row(st, SITE_INTAKE, thread_ts)["summary"] == site_case


@pytest.mark.parametrize("new_turn", [False, True])
def test_given_site_handoff_when_repeated_then_one_thread_post_and_one_queue_row(tmp_path, new_turn):
    poster = SayPoster()
    db_path = tmp_path / "handoff.db"
    st = store.Store(db_path)
    thread_ts = "1234567890.010000"
    targets = [[SITE_INTAKE, thread_ts, "U1"]]
    st.open_turn("T1", "general", targets, authority="task", trigger_ts=thread_ts)
    case = f"{sayd.OPS_STAFF_TEXT}\n\nНе видна скидка."
    for turn_id in ("T1", "T2" if new_turn else "T1"):
        if turn_id == "T2":
            st.close_turn("T1")
            st = store.Store(db_path)  # a fresh connection, as after a restart
            st.open_turn(turn_id, "general", targets, authority="task", trigger_ts=thread_ts)
        assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                                   {"turn_id": turn_id, "text": case}, routes=ROUTES) == {"ok": True}
    assert len(poster.posts) == 1
    assert poster.posts[0][2] == sayd.SITE_QUEUED_ACK
    assert len(st.watch_queue_items()) == 1




def test_given_legacy_thread_claim_when_new_trigger_arrives_then_no_false_duplicate(tmp_path):
    db_path = tmp_path / "handoff.db"
    thread_ts = "1234567890.010000"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE site_owner_handoffs (channel TEXT, thread_ts TEXT, delivered INTEGER)")
        db.execute("INSERT INTO site_owner_handoffs VALUES (?, ?, 1)", (SITE_INTAKE, thread_ts))
    st = store.Store(db_path)
    poster = SayPoster()
    targets = [[SITE_INTAKE, thread_ts, "U1"]]
    request = {"turn_id": "T", "trigger_ts": thread_ts, "text": f"{sayd.OPS_STAFF_TEXT}\n\nНе видна скидка."}
    st.open_turn("T", "general", targets, authority="task")
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               request, routes=ROUTES) == {"ok": False, "reason": "no-trigger-ts"}
    assert poster.posts == []
    st.open_turn("T", "general", targets, authority="task", trigger_ts="1234567890.020000")
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               request, routes=ROUTES) == {"ok": True}
    assert len(poster.posts) == 1


def test_given_missing_trigger_ts_when_site_handoff_then_refused(tmp_path):
    _, st, _, _, _ = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    poster = SayPoster()
    targets = [[SITE_INTAKE, thread_ts, "U1"]]
    request = {"turn_id": "T", "text": f"{sayd.OPS_STAFF_TEXT}\n\nНе видна скидка."}
    st.open_turn("T", "general", targets, authority="task")
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               request, routes=ROUTES) == {"ok": False, "reason": "no-trigger-ts"}
    assert poster.posts == []


def test_given_delivered_handoff_when_same_trigger_retries_then_ok_without_second_post(tmp_path):
    poster = SayPoster()
    db_path = tmp_path / "handoff.db"
    st = store.Store(db_path)
    thread_ts = "1234567890.010000"
    targets = [[SITE_INTAKE, thread_ts, "U1"]]
    case = f"{sayd.OPS_STAFF_TEXT}\n\nНе видна скидка."
    st.open_turn("T1", "general", targets, authority="task", trigger_ts=thread_ts)
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               {"turn_id": "T1", "text": case}, routes=ROUTES) == {"ok": True}
    st.close_turn("T1")
    st.open_turn("T2", "general", targets, authority="task", trigger_ts=thread_ts)
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               {"turn_id": "T2", "text": case}, routes=ROUTES) == {"ok": True}
    assert len(poster.posts) == 1


def test_given_enqueue_failure_when_site_handoff_then_no_thread_post_and_audited(tmp_path, monkeypatch):
    _, st, _, _, audit = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    st.open_turn("T", "general", [[SITE_INTAKE, thread_ts, "U1"]], authority="task", trigger_ts=thread_ts)
    poster = SayPoster()

    def boom(item, *, now):
        raise sqlite3.OperationalError("enqueue down")

    monkeypatch.setattr(st, "watch_enqueue_item", boom)
    request = {"turn_id": "T", "text": f"{sayd.OPS_STAFF_TEXT}\n\nНе видна скидка."}
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {}, request, routes=ROUTES,
                             audit=audit) == {"ok": False}
    assert poster.posts == []
    assert st.watch_queue_items() == []
    assert audit.records[-1] == ("site-handoff-failed", {"reason": "enqueue", "channel": SITE_INTAKE,
                                                           "ts": thread_ts})


def test_given_definite_slack_rejection_when_handoff_retries_then_owner_dm_not_second_post(tmp_path):
    _, st, _, _, _ = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    st.open_turn("T", "general", [[SITE_INTAKE, thread_ts, "U1"]], authority="task",
                 trigger_ts=thread_ts, complaint="Не видна скидка.")
    st.record_ops_notice("T", staff=False)  # a previous hh-ops DM must not swallow a handoff failure
    request = {"turn_id": "T", "text": f"{sayd.OPS_STAFF_TEXT}\n\nНе видна скидка."}

    class Web:
        def chat_postMessage(self, **kwargs):
            return {"ok": False, "error": "not_in_channel"}

    assert sayd.handle_request(st, slack_ops.Slack(Web()), roles.DEFAULT_OWNER_ID, lambda _: {},
                               request, routes=ROUTES) == {"ok": False}
    info = st.turn_info("T")
    assert info["posts"] == 0 and info["say_attempts"] == 1
    poster = SayPoster()
    box = Box()
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               request, routes=ROUTES) == {"ok": True}
    assert len(poster.posts) == 1 and poster.posts[0][2] == sayd.SITE_QUEUED_ACK
    st.close_turn("T")
    sayd.retry_ops_owner_alerts(st, poster, inbox=box)
    records = [rec for rec in box.records if "site-handoff" in rec[1]]
    assert len(records) == 1
    assert roles.DEFAULT_OWNER_ID not in " ".join(records[0][2])


def test_given_slack_success_when_delivery_write_fails_then_no_repeat_and_owner_dm(tmp_path, monkeypatch):
    poster = SayPoster()
    db_path = tmp_path / "handoff.db"
    st = store.Store(db_path)
    thread_ts = "1234567890.010000"
    targets = [[SITE_INTAKE, thread_ts, "U1"]]
    st.open_turn("T", "general", targets, authority="task", trigger_ts=thread_ts, complaint="Не видна скидка.")

    def fail(*args):
        raise sqlite3.OperationalError("synthetic delivery write failure")

    monkeypatch.setattr(st, "record_site_owner_handoff", fail)
    request = {"turn_id": "T", "text": f"{sayd.OPS_STAFF_TEXT}\n\nНе видна скидка."}
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               request, routes=ROUTES) == {"ok": True}
    assert st.turn_info("T")["posts"] == 1
    st.close_turn("T")
    st = store.Store(db_path)
    st.open_turn("retry", "general", targets, authority="task", trigger_ts=thread_ts)
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               {**request, "turn_id": "retry"}, routes=ROUTES) == {"ok": True}
    box = Box()
    sayd.retry_ops_owner_alerts(st, poster, inbox=box)
    assert len([text for channel, ts, text, _ in poster.posts if (channel, ts) == (SITE_INTAKE, thread_ts)]) == 1
    records = [rec for rec in box.records if "site-handoff" in rec[1]]
    assert len(records) == 1 and "posted-record-failed" in records[0][1]


def test_given_ambiguous_slack_failure_when_handoff_repeats_then_no_false_delivery(tmp_path):
    _, st, _, _, _ = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    st.open_turn("T", "general", [[SITE_INTAKE, thread_ts, "U1"]], authority="task", trigger_ts=thread_ts)
    seen = []

    class Poster(SayPoster):
        def post(self, channel, text, **kwargs):
            seen.append(text)
            raise slack_ops.SlackError()

    request = {"turn_id": "T", "text": f"{sayd.OPS_STAFF_TEXT}\n\nНе видна скидка."}
    assert sayd.handle_request(st, Poster(), roles.DEFAULT_OWNER_ID, lambda _: {}, request, routes=ROUTES) == {"ok": False}
    assert sayd.handle_request(st, Poster(), roles.DEFAULT_OWNER_ID, lambda _: {}, request, routes=ROUTES) == {"ok": False}
    assert len(seen) == 1 and st.turn_info("T")["posts"] == 0
    alert = st.take_ops_owner_alert("T", 3)
    assert alert is not None and "send-unknown" in alert


def test_given_long_handoff_when_queued_then_thread_ack_is_one_short_post(tmp_path):
    _, st, _, _, _ = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    st.open_turn("T", "general", [[SITE_INTAKE, thread_ts, "U1"]], authority="task", trigger_ts=thread_ts)
    poster = SayPoster()
    request = {"turn_id": "T", "text": f"{sayd.OPS_STAFF_TEXT}\n\n" + "Не видна скидка. " * 500}
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {}, request, routes=ROUTES) == {"ok": True}
    assert len(poster.posts) == 1 and poster.posts[0][2] == sayd.SITE_QUEUED_ACK


def test_given_inline_contacts_when_site_handoff_queued_then_digest_masks_them(tmp_path):
    _, st, _, _, _ = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    st.open_turn("T", "general", [[SITE_INTAKE, thread_ts, "U1"]], authority="task", trigger_ts=thread_ts)
    poster = SayPoster()
    case = "Скидки нет, клиент: Иван Петров, адрес доставки: Тверская, дом 7"
    sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                        {"turn_id": "T", "text": f"{sayd.OPS_STAFF_TEXT}\n\n{case}"}, routes=ROUTES)
    row = _site_watch_row(st, SITE_INTAKE, thread_ts)
    assert "Иван" not in row["summary"] and "Тверская" not in row["summary"]
    assert "клиент: [контакт скрыт]" in row["summary"]


@pytest.mark.parametrize("thread_flag,mention_author,expect_handoff", [
    ("own", False, True),
    ("sub", False, False),
    (None, True, True),
    ("own", True, True),
    ("sub", True, False),
])
def test_given_site_prefix_when_thread_or_mention_then_handoff_not_bypassed(
    tmp_path, thread_flag, mention_author, expect_handoff,
):
    """Own thread (--thread or default) handoffs; another delivered thread is refused."""
    _, st, _, _, audit = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    sub_ts = "1234567890.011000"
    owner = "U1234567"
    routes = {**ROUTES, "roles": {**ROUTES["roles"], "owner": owner}}
    st.open_turn("T", "general", [[SITE_INTAKE, thread_ts, "U1"]], authority="report", trigger_ts=thread_ts)
    st.record_turn_threads("T", SITE_INTAKE, [sub_ts])
    poster = SayPoster()
    address = "Тверская, дом 7"
    case = f"<@{owner}> Не видна скидка, адрес: {address}"
    request = {"turn_id": "T", "text": f"{sayd.OPS_STAFF_TEXT}\n\n{case}"}
    if mention_author:
        request["mention_author"] = True
    if thread_flag == "own":
        request["thread"] = thread_ts
    elif thread_flag == "sub":
        request["thread"] = sub_ts
    result = sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {}, request, routes=routes,
                                 audit=audit)
    if expect_handoff:
        assert result == {"ok": True}
        assert len(poster.posts) == 1
        assert poster.posts[0][2] == sayd.SITE_QUEUED_ACK
        assert "<@" not in poster.posts[0][2]
        assert address not in poster.posts[0][2]
        row = _site_watch_row(st, SITE_INTAKE, thread_ts)
        assert "Не видна скидка" in row["summary"]
        assert address not in row["summary"] or "[контакт скрыт]" in row["summary"]
    else:
        assert result == {"ok": False, "reason": "other-thread"}
        assert poster.posts == []
        assert st.watch_queue_items() == []
        assert audit.records[-1] == ("site-handoff-refused", {"reason": "other-thread"})


def test_given_site_prefix_when_own_and_other_thread_in_one_turn_then_one_handoff(tmp_path):
    _, st, _, _, audit = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    sub_ts = "1234567890.011000"
    st.open_turn("T", "general", [[SITE_INTAKE, thread_ts, "U1"]], authority="report", trigger_ts=thread_ts)
    st.record_turn_threads("T", SITE_INTAKE, [sub_ts])
    poster = SayPoster()
    own_case = f"{sayd.OPS_STAFF_TEXT}\n\nНа сайте не видно скидки."
    other_case = f"{sayd.OPS_STAFF_TEXT}\n\nДругая жалоба в подтреде."
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               {"turn_id": "T", "text": own_case}, routes=ROUTES, audit=audit) == {"ok": True}
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               {"turn_id": "T", "text": other_case, "thread": sub_ts},
                               routes=ROUTES, audit=audit) == {"ok": False, "reason": "other-thread"}
    assert len(poster.posts) == 1 and poster.posts[0][2] == sayd.SITE_QUEUED_ACK
    assert len(st.watch_queue_items()) == 1
    assert _site_watch_row(st, SITE_INTAKE, thread_ts)["summary"] == "На сайте не видно скидки."
    assert ("site-handoff-refused", {"reason": "other-thread"}) in audit.records


def test_given_nonmatching_prefix_on_site_channel_when_posted_then_guard_applies(tmp_path):
    _, st, _, _, _ = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    owner = "U1234567"
    routes = {**ROUTES, "roles": {**ROUTES["roles"], "owner": owner}}
    st.open_turn("T", "general", [[SITE_INTAKE, thread_ts, "U1"]], authority="report", trigger_ts=thread_ts)
    poster = SayPoster()
    case = f"<@{owner}> Не видна скидка."
    assert sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                               {"turn_id": "T", "text": case}, routes=routes) == {"ok": True}
    assert "<@" not in poster.posts[0][2]
    assert st.watch_queue_items() == []


def test_given_site_handoff_when_queued_then_no_watch_route_row(tmp_path):
    _, st, _, _, _ = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    st.open_turn("T", "general", [[SITE_INTAKE, thread_ts, "U1"]], authority="task", trigger_ts=thread_ts)
    poster = SayPoster()
    sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                        {"turn_id": "T", "text": f"{sayd.OPS_STAFF_TEXT}\n\nНе видна скидка."}, routes=ROUTES)
    assert st._db.execute("SELECT COUNT(*) FROM watch_route").fetchone()[0] == 0


def test_action_notice_text_mentions_the_approver_only(tmp_path):
    notice = roles.action_notice_text(ROUTES, INTAKE, "1730000000.123456")
    assert notice.count("<@") == 1 and roles.DEFAULT_OWNER_ID not in notice


def test_given_empty_case_when_followed_by_real_case_then_only_real_case_hits_digest(tmp_path):
    _, st, _, _, _ = make_listener(tmp_path)
    thread_ts = "1234567890.010000"
    st.open_turn("T", "general", [[SITE_INTAKE, thread_ts, "U1"]], authority="task", trigger_ts=thread_ts)
    poster = SayPoster()
    case = "Скидки нет <@U999> <!here> <!channel> <!everyone> +7 (900) 000-01-02 <mailto:demo@example.test|demo@example.test>"
    for part in ("   ", case):
        sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {},
                            {"turn_id": "T", "text": f"{sayd.OPS_STAFF_TEXT}\n\n{part}"}, routes=ROUTES)
    assert len(poster.posts) == 2
    assert sayd.OPS_STAFF_TEXT in poster.posts[0][2]
    assert poster.posts[1][2] == sayd.SITE_QUEUED_ACK
    row = _site_watch_row(st, SITE_INTAKE, thread_ts)
    assert "Скидки нет" in row["summary"] and "<@" not in row["summary"]
    for private in ("U999", "<!", "900", "000", "demo@example.test"):
        assert private not in row["summary"]


@pytest.mark.parametrize("investigate", [False, True])
def test_given_site_turn_with_missing_prompt_when_run_then_fails_before_model(tmp_path, monkeypatch, investigate):
    runner, _, poster, claude, audit = make(tmp_path)
    box = Box()
    monkeypatch.setattr(sayd.inbox_mod, "Inbox", lambda **kwargs: box)
    monkeypatch.setattr(turns, "PROMPT_DIR", tmp_path)
    item = event(1, channel=SITE_INTAKE, thread_ts="1234567890.010000", investigate=investigate,
                 text=("Не видны баллы по 00001H_ <!here> demo@example.test\nФИО: Тестова Мария Ивановна\n"
                       "Адрес: Тестовая 2\nexample.test/customer/42\nexample.test:8443/customer/42\n"
                       "example.test#customer-42\nAuthorization: Bearer fake-value\nAuthorization=Basic fake-basic"))
    runner.run_batch("general", [item])
    assert not claude.calls and poster.posts == [(SITE_INTAKE, item["thread_ts"], turns.MODEL_DOWN_TEXT)]
    assert len(box.records) == 1  # the alert is a coordinator-inbox record, no DM
    notice = box.records[0][1] + "\n".join(box.records[0][2])
    assert "site-intake" in notice and "Не видны баллы по 00001H_" in notice
    assert "[почта скрыта]" in notice
    assert all(value not in notice for value in (
        "demo@", "example.test", ":8443", "/customer/42", "#customer-42", "<!here>",
        "Тестова", "Тестовая", "fake-value", "fake-basic",
    ))
    assert any(kind == "turn_failed" for kind, _ in audit.records)


def test_given_complaint_when_read_op_fails_then_the_inbox_record_has_original_masked_text(tmp_path, monkeypatch):
    runner, st, _, _, _ = make(tmp_path)
    poster = SayPoster()
    poster.post_thread = lambda channel, ts, text: poster.post(channel, text, thread_ts=ts)
    box = Box()
    monkeypatch.setattr(sayd.inbox_mod, "Inbox", lambda **kwargs: box)

    def use_ops(env, **kwargs):
        request = {"turn_id": env["HH_TURN_ID"], "ops_argv": ["till-health"], "text": "подмена жалобы"}
        sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {}, request, routes=ROUTES)
        return 0, '{}'

    runner.claude = use_ops
    item = event(1, channel=INTAKE, thread_ts="1234567890.010000", investigate=True,
                 text="Списались баллы по 00001H_, позвоните +7 (900) 000-01-02 <!here> demo@example.test")
    runner.run_batch("general", [item])
    notice = "\n".join(title + "\n" + "\n".join(body) for _key, title, body in box.records)
    assert "Списались баллы по 00001H_" in notice and "slack.com/archives/" in notice
    assert all(value not in notice for value in ("подмена жалобы", "921", "<!here>", "demo@example.test"))




