"""Explicit hh-say --handoff (18.12.2026 incident): a real handover never
depends on the model reproducing the «Проверяю, ответ будет здесь.» prefix,
a plain post promising a handover is refused (no false promises), and
--handoff in any other staff thread leaves one coordinator record and one ack."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import pytest
from test_hh_hh_say import FakeServer, env_for
from test_hh_listener import ROUTES, make_listener
from test_hh_sayd import FakePoster as SayPoster
from test_hh_staff_replies import Box

from tools.hh import hh_say, roles, sayd

SITE_INTAKE = _HH_SITE
INTAKE = _HH_INTAKE
THREAD_TS = "1234567890.010000"
CASE = ("На новом сайте не работает расчёт доставки СДЭК, а Яндекс Доставка выдаёт ошибку. "
        "На боевом сайте обе доставки работают нормально.")
LIVE_TEXT = ("Сам проверить доставку на сайте я не могу, и готовой задачи по этому сбою "
             "пока нет. Передаю разработчикам.\n\n" + CASE)


def site_turn(st, channel=SITE_INTAKE):
    st.open_turn("T", "loyalty-intake", [[channel, THREAD_TS, "U1"]], authority="report",
                 trigger_ts=THREAD_TS)


def routes_with_owner():
    return {**ROUTES, "roles": {**ROUTES["roles"], "owner": "U1234567"}}


def site_watch_rows(st):
    return [row for row in st.watch_queue_items() if row["channel"] == SITE_INTAKE]


def handoff_request(case=CASE, **over):
    request, _ = hh_say.build_request(["--slot", "1", "--handoff", case], "",
                                      {"HH_TURN_ID": "T", "HH_SAY_SOCKET": "fake.sock"})
    return {**request, **over}


def run(st, poster, request, audit, box=None):
    return sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {}, request,
                               routes=routes_with_owner(), audit=audit, inbox=box)


def test_given_live_promise_text_without_flag_when_posted_then_refused_and_audited(tmp_path):
    """The literal 18.12 post: promise words in a plain staff post are
    refused with `handover-without-handoff`, nothing goes to Slack."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    poster = SayPoster()
    assert run(st, poster, {"turn_id": "T", "text": LIVE_TEXT}, audit) == {
        "ok": False, "reason": "handover-without-handoff"}
    assert poster.posts == [] and poster.dms == []
    assert any(kind == "say-refused" and fields.get("reason") == "handover-without-handoff"
               for kind, fields in audit.records)


@pytest.mark.parametrize("text", [
    "Задача заведена, ждите ответа.",
    "Ушло в работу, проверим сегодня.",
    "Передам на проверку позже.",
    "Передал разработчикам, ответ будет здесь.",
])
def test_given_promise_wording_without_flag_when_posted_then_refused(tmp_path, text):
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    poster = SayPoster()
    assert run(st, poster, {"turn_id": "T", "text": text}, audit) == {
        "ok": False, "reason": "handover-without-handoff"}
    assert poster.posts == []
    assert any(kind == "say-refused" and fields.get("reason") == "handover-without-handoff"
               for kind, fields in audit.records)


@pytest.mark.parametrize("text", [
    "Передаем разработчикам, ответ будет здесь.",
    "Кейс передаётся в работу.",
    "Направляю на проверку, номер заказа 00001H_.",
])
def test_given_extended_handover_wordings_when_posted_then_refused(tmp_path, text):
    """передаём/передаётся/направляю (+ отправил/направил) before the same
    targets promise a handover just like «передам»: refused (review note 1).
    Person names are deliberately not targets — too broad."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    poster = SayPoster()
    assert run(st, poster, {"turn_id": "T", "text": text}, audit) == {
        "ok": False, "reason": "handover-without-handoff"}
    assert poster.posts == []


def test_given_normal_word_dalshe_when_posted_then_not_refused(tmp_path):
    """«дальше» is an ordinary word, not a handover target: «Клиент передал
    карту, дальше пробейте чек» must post (review note 3, no false refusal).
    «передал дальше в работу» stays refused via «в работу»."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    poster = SayPoster()
    text = "Клиент передал карту, дальше пробейте чек."
    assert run(st, poster, {"turn_id": "T", "text": text}, audit) == {"ok": True}
    assert len(poster.posts) == 1
    assert not any(kind == "say-refused" for kind, _ in audit.records)


def test_given_handoff_flag_when_posted_then_watch_item_ack_and_audit(tmp_path):
    """--handoff hands the case over exactly like the old prefix path: one
    watch row, one SITE_QUEUED_ACK, `site-handoff-queued`; the same key is
    deduped."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    poster = SayPoster()
    request = handoff_request()
    assert request["handoff"] is True
    assert run(st, poster, request, audit) == {"ok": True}
    assert [text for _, _, text, _ in poster.posts] == [sayd.SITE_QUEUED_ACK]
    (row,) = site_watch_rows(st)
    assert row["ts"] == THREAD_TS and row["who"] == "U1" and CASE in row["summary"]
    assert any(kind == "site-handoff-queued" for kind, _ in audit.records)
    # A second call with the same key is deduped: still one post, one row.
    assert run(st, poster, request, audit) == {"ok": True}
    assert len(poster.posts) == 1 and len(site_watch_rows(st)) == 1


def test_given_staff_thread_handoff_when_flag_then_one_inbox_record_one_ack_and_dedupe(tmp_path):
    """--handoff in a non-site staff channel thread: ONE durable
    coordinator-inbox record (route._escalate shape), ONE fixed ack in the
    thread, an audit record — and a repeated call dedupes on the same key:
    no second submit, no second ack."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st, channel=_HH_INTAKE)
    poster = SayPoster()
    box = Box()
    request = handoff_request("Кассир спрашивает про баллы, проверка недоступна.")
    assert run(st, poster, request, audit, box=box) == {"ok": True}
    (key, title, body) = box.records[0]
    assert len(box.records) == 1
    assert key.startswith(f"handoff:{_HH_INTAKE}:{THREAD_TS}:T:")
    assert title == "H_H: передача из Slack"
    joined = title + "\n" + "\n".join(body)
    assert "проверка недоступна" in joined
    assert roles.message_link(_HH_INTAKE, THREAD_TS) in joined  # permalink line, intact
    assert [text for _, _, text, _ in poster.posts] == [sayd.SITE_QUEUED_ACK]
    assert any(kind == "staff-handoff-recorded" for kind, _ in audit.records)
    # The same key again: still one record, one ack.
    assert run(st, poster, request, audit, box=box) == {"ok": True}
    assert len(box.records) == 1 and len(poster.posts) == 1


class FailingBox:
    """The inbox sink is down (the submit fails)."""

    def submit(self, key, title, body):
        return False


def test_given_failing_inbox_when_handoff_then_nothing_posted_handoff_unavailable(tmp_path):
    """A failed inbox submit posts nothing anywhere and reports
    handoff-unavailable with an audit record; the claim is released."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st, channel=_HH_INTAKE)
    poster = SayPoster()
    request = handoff_request("Не сходится расчёт.")
    assert run(st, poster, request, audit, box=FailingBox()) == {
        "ok": False, "reason": "handoff-unavailable"}
    assert poster.posts == [] and poster.dms == []
    assert any(kind == "staff-handoff-failed" for kind, _ in audit.records)
    # The claim was released: a retry may submit again.
    box = Box()
    assert run(st, poster, request, audit, box=box) == {"ok": True}
    assert len(box.records) == 1


def test_given_no_inbox_when_handoff_then_handoff_unavailable_and_audited(tmp_path):
    """No sink wired: the honest no (handoff-unavailable), nothing posted."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st, channel=_HH_INTAKE)
    poster = SayPoster()
    assert run(st, poster, handoff_request("Не сходится расчёт."), audit) == {
        "ok": False, "reason": "handoff-unavailable"}
    assert poster.posts == [] and poster.dms == []
    assert any(kind == "staff-handoff-failed" for kind, _ in audit.records)


@pytest.mark.parametrize("dm", ["D123456", "G987654"])  # G: legacy group DM / mpim
def test_given_handoff_in_dm_when_posted_then_refused_and_audited(tmp_path, dm):
    """A DM or group-DM destination is never a staff handoff: refused,
    nothing posted (round 2: legacy "G"/mpim covered too)."""
    _, st, _, _, audit = make_listener(tmp_path)
    st.open_turn("T", "loyalty-intake", [[dm, THREAD_TS, "U1"]],
                 authority="report", trigger_ts=THREAD_TS)
    poster = SayPoster()
    assert run(st, poster, handoff_request("Не сходится расчёт."), audit) == {
        "ok": False, "reason": "dm-channel"}
    assert poster.posts == [] and poster.dms == []
    assert audit.records[-1] == ("site-handoff-refused", {"reason": "dm-channel"})


def test_given_handoff_without_trigger_ts_in_staff_channel_then_turn_id_keys_the_case(tmp_path):
    """Non-site turns carry no trigger_ts (turns.py records it only for site
    intake): the turn id and the case text key the case, so the honest handoff
    stays reachable through the live runner."""
    _, st, _, _, audit = make_listener(tmp_path)
    st.open_turn("T", "loyalty-intake", [[_HH_INTAKE, THREAD_TS, "U1"]], authority="report")
    poster = SayPoster()
    box = Box()
    assert run(st, poster, handoff_request("Не сходится расчёт."), audit, box=box) == {"ok": True}
    key, _title, _body = box.records[0]
    assert key.startswith(f"handoff:{_HH_INTAKE}:{THREAD_TS}:T:")
    assert roles.message_link(_HH_INTAKE, THREAD_TS) in "\n".join(_body)  # permalink: the thread root
    assert [text for _, _, text, _ in poster.posts] == [sayd.SITE_QUEUED_ACK]
    # The same key again (same turn): still one record, one ack.
    assert run(st, poster, handoff_request("Не сходится расчёт."), audit, box=box) == {"ok": True}
    assert len(box.records) == 1 and len(poster.posts) == 1


def test_given_second_case_in_same_thread_on_later_turn_then_submits_and_acks_again(tmp_path):
    """The dedupe key is per case, not per thread (round 2): a different
    case in the same thread on a later turn submits and acks again — the
    old thread-wide key silenced exactly this second question."""
    _, st, _, _, audit = make_listener(tmp_path)
    poster, box = SayPoster(), Box()
    st.open_turn("T1", "loyalty-intake", [[_HH_INTAKE, THREAD_TS, "U1"]], authority="report")
    first = {**handoff_request("Кассир спрашивает про баллы, проверка недоступна."), "turn_id": "T1"}
    assert run(st, poster, first, audit, box=box) == {"ok": True}
    st.open_turn("T2", "loyalty-intake", [[_HH_INTAKE, THREAD_TS, "U1"]], authority="report")
    second = {**handoff_request("Не сходится расчёт доставки."), "turn_id": "T2"}
    assert run(st, poster, second, audit, box=box) == {"ok": True}
    assert len(box.records) == 2 and len(poster.posts) == 2
    assert box.records[0][0] != box.records[1][0]
    assert any(kind == "staff-handoff-recorded" for kind, _ in audit.records)


def test_given_two_cases_in_one_turn_when_handed_off_then_neither_is_lost(tmp_path):
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st, channel=_HH_INTAKE)
    poster, box = SayPoster(), Box()
    for case in ("Не видны баллы на кассе.", "Не сходится расчёт доставки."):
        assert run(st, poster, handoff_request(case), audit, box=box) == {"ok": True}
    assert len({key for key, _, _ in box.records}) == 2 and len(poster.posts) == 2


class AckExplodesPoster(SayPoster):
    """The ack post ends with an unknown outcome (generic failure)."""

    def post(self, channel, text, thread_ts=None, **style):
        raise RuntimeError("slack timeout, outcome unknown")


def test_given_stuck_claim_when_repeated_then_in_flight_reason_and_audit(tmp_path):
    """A claim whose ack outcome is unknown (delivered=0) never reports a
    bare {"ok": False}: the repeat gets handoff-in-flight with an audit
    record (round 2). Later turns stay unaffected: their keys differ."""
    _, st, _, _, audit = make_listener(tmp_path)
    st.open_turn("T", "loyalty-intake", [[_HH_INTAKE, THREAD_TS, "U1"]], authority="report")
    poster = SayPoster()
    request = handoff_request("Не сходится расчёт.")
    # The ack of the first attempt ended unknown: its claim stays.
    assert run(st, AckExplodesPoster(), request, audit, box=Box())["reason"] == "ack-unknown"
    assert run(st, poster, request, audit, box=Box()) == {"ok": False, "reason": "handoff-in-flight"}
    assert poster.posts == []
    assert any(kind == "site-handoff-refused" and fields.get("reason") == "handoff-in-flight"
               for kind, fields in audit.records)
    # A later turn in the same thread is not blocked by the stuck claim.
    st.open_turn("T2", "loyalty-intake", [[_HH_INTAKE, THREAD_TS, "U1"]], authority="report")
    later = {**handoff_request("Другой вопрос по заказу."), "turn_id": "T2"}
    assert run(st, poster, later, audit, box=Box()) == {"ok": True}
    assert len(poster.posts) == 1


def test_given_unknown_ack_outcome_when_repeated_then_in_flight_not_bare_no(tmp_path):
    """The ack post ends unknown: the claim stays (no double ack), the call
    reports ack-unknown, and a repeat of the same case gets
    handoff-in-flight with an audit record — never a bare {"ok": False}
    (round 2)."""
    _, st, _, _, audit = make_listener(tmp_path)
    st.open_turn("T", "loyalty-intake", [[_HH_INTAKE, THREAD_TS, "U1"]], authority="report")
    request = handoff_request("Не сходится расчёт.")
    box = Box()
    assert run(st, AckExplodesPoster(), request, audit, box=box) == {
        "ok": False, "reason": "ack-unknown"}
    assert len(box.records) == 1
    assert run(st, AckExplodesPoster(), request, audit, box=box) == {
        "ok": False, "reason": "handoff-in-flight"}
    assert len(box.records) == 1  # nothing submitted twice
    assert any(kind == "site-handoff-refused" and fields.get("reason") == "handoff-in-flight"
               for kind, fields in audit.records)


def test_given_handoff_to_known_foreign_thread_in_staff_channel_then_refused(tmp_path):
    """A handoff is for the case's own thread: a delivered foreign thread is
    refused like on site intake, in every staff channel."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st, channel=_HH_INTAKE)
    st.record_turn_threads("T", _HH_INTAKE, ["1234567890.011000"])
    poster = SayPoster()
    request = handoff_request("Не сходится расчёт.", thread="1234567890.011000")
    assert run(st, poster, request, audit) == {"ok": False, "reason": "other-thread"}
    assert poster.posts == []
    assert audit.records[-1] == ("site-handoff-refused", {"reason": "other-thread"})


def test_given_handoff_with_no_thread_at_all_then_refused(tmp_path, monkeypatch):
    """Defensive: nothing to ack into — refused, nothing posted."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st, channel=_HH_INTAKE)
    poster = SayPoster()
    monkeypatch.setattr(sayd, "resolve", lambda *a, **k: (_HH_INTAKE, None, "U1"))
    assert run(st, poster, handoff_request("Не сходится расчёт."), audit) == {
        "ok": False, "reason": "no-thread"}
    assert poster.posts == []


def test_given_handoff_flag_in_foreign_thread_when_posted_then_refused_and_audited(tmp_path):
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    st.record_turn_threads("T", SITE_INTAKE, ["1234567890.011000"])
    poster = SayPoster()
    request = handoff_request("Не сходится расчёт.", thread="1234567890.011000")
    assert run(st, poster, request, audit) == {"ok": False, "reason": "other-thread"}
    assert poster.posts == [] and st.watch_queue_items() == []
    assert audit.records[-1] == ("site-handoff-refused", {"reason": "other-thread"})


def test_given_plain_helpful_reply_when_posted_then_normal_delivery(tmp_path):
    """A reply without handover words is never falsely refused."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    poster = SayPoster()
    text = "Проверьте, пожалуйста, номер заказа."
    assert run(st, poster, {"turn_id": "T", "text": text}, audit) == {"ok": True}
    assert poster.posts == [(SITE_INTAKE, THREAD_TS, text, {})]
    assert not any(kind == "say-refused" for kind, _ in audit.records)


def test_given_promise_word_in_other_context_when_no_target_then_posts(tmp_path):
    """«передал» without a handover target is not a promise: no false refusal."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    poster = SayPoster()
    text = "Чек передал кассир, баллы начислены."
    assert run(st, poster, {"turn_id": "T", "text": text}, audit) == {"ok": True}
    assert len(poster.posts) == 1


def test_given_legacy_checking_prefix_when_posted_then_site_handoff_still_fires(tmp_path):
    """Backward compat: the fixed «Проверяю, ответ будет здесь.» prefix path
    keeps working unchanged."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    poster = SayPoster()
    text = f"{sayd.OPS_STAFF_TEXT}\n\n{CASE}"
    assert run(st, poster, {"turn_id": "T", "text": text}, audit) == {"ok": True}
    assert [t for _, _, t, _ in poster.posts] == [sayd.SITE_QUEUED_ACK]
    assert any(kind == "site-handoff-queued" for kind, _ in audit.records)


def test_given_handoff_flag_when_cli_runs_then_request_carries_the_boolean(tmp_path):
    server = FakeServer(tmp_path)
    assert hh_say.run(["--slot", "1", "--handoff", CASE], stdin="", env=env_for(server)) == 0
    assert server.requests[0]["handoff"] is True
    server.close()


def test_given_refused_handoff_when_cli_runs_then_exit_is_non_zero(tmp_path):
    server = FakeServer(tmp_path, reply=b'{"ok": false}\n')
    assert hh_say.run(["--slot", "1", "--handoff", CASE], stdin="", env=env_for(server)) == 3
    server.close()


def test_given_site_channel_without_thread_when_handoff_refused_then_reason_is_no_thread(tmp_path, monkeypatch):
    """A site channel with no thread reports no-thread, not
    not-intake-channel (review note 6). resolve never yields an empty
    thread today, so the destination is pinned here to test the reason
    mapping of the defensive branch."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    poster = SayPoster()
    monkeypatch.setattr(sayd, "resolve", lambda *a, **k: (SITE_INTAKE, None, "U1"))
    assert run(st, poster, handoff_request(CASE), audit) == {"ok": False, "reason": "no-thread"}
    assert audit.records[-1] == ("site-handoff-refused", {"reason": "no-thread"})
    assert poster.posts == [] and site_watch_rows(st) == []


def test_given_handoff_flag_on_wrapup_destination_when_posted_then_refused_and_audited(tmp_path):
    """--handoff together with the wrap-up destination is refused with an
    audit record, not silently dropped (review note 7)."""
    _, st, _, _, audit = make_listener(tmp_path)
    st.open_turn("W", "general", [], authority="wrapup")
    poster = SayPoster()
    request = {"turn_id": "W", "text": "итог дня", "owner_dm": True, "handoff": True}
    assert run(st, poster, request, audit) == {"ok": False, "reason": "owner-channel"}
    assert poster.posts == [] and poster.dms == []
    assert audit.records[-1] == ("site-handoff-refused", {"reason": "owner-channel"})


def test_given_non_bool_handoff_when_posted_then_refused(tmp_path):
    """A handoff field that is not a boolean is refused like every other
    forged field, before the wrap-up branch runs (review note 7)."""
    _, st, _, _, audit = make_listener(tmp_path)
    st.open_turn("W", "general", [], authority="wrapup")
    poster = SayPoster()
    assert run(st, poster, {"turn_id": "W", "text": "итог", "owner_dm": True, "handoff": "yes"},
               audit) == {"ok": False}
    assert poster.posts == [] and poster.dms == []
