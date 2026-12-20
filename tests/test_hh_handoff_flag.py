"""Explicit hh-say --handoff (18.12.2026 incident): a real handover never
depends on the model reproducing the «Проверяю, ответ будет здесь.» prefix,
a plain post promising a handover is refused (no false promises), and
--handoff outside the site-intake conditions is refused, not silently
dropped."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import pytest
from test_hh_hh_say import FakeServer, env_for
from test_hh_listener import ROUTES, make_listener
from test_hh_sayd import FakePoster as SayPoster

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


def run(st, poster, request, audit):
    return sayd.handle_request(st, poster, roles.DEFAULT_OWNER_ID, lambda _: {}, request,
                               routes=routes_with_owner(), audit=audit)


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
    watch row, one SITE_DIGEST_ACK, `site-handoff-queued`; the same key is
    deduped."""
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st)
    poster = SayPoster()
    request = handoff_request()
    assert request["handoff"] is True
    assert run(st, poster, request, audit) == {"ok": True}
    assert [text for _, _, text, _ in poster.posts] == [sayd.SITE_DIGEST_ACK]
    (row,) = site_watch_rows(st)
    assert row["ts"] == THREAD_TS and row["who"] == "U1" and CASE in row["summary"]
    assert any(kind == "site-handoff-queued" for kind, _ in audit.records)
    # A second call with the same key is deduped: still one post, one row.
    assert run(st, poster, request, audit) == {"ok": True}
    assert len(poster.posts) == 1 and len(site_watch_rows(st)) == 1


def test_given_handoff_flag_outside_site_channel_when_posted_then_refused_and_audited(tmp_path):
    _, st, _, _, audit = make_listener(tmp_path)
    site_turn(st, channel=INTAKE)
    poster = SayPoster()
    assert run(st, poster, handoff_request("Не сходится расчёт."), audit) == {
        "ok": False, "reason": "not-site-channel"}
    assert poster.posts == [] and site_watch_rows(st) == []
    assert audit.records[-1] == ("site-handoff-refused", {"reason": "not-site-channel"})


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
    assert [t for _, _, t, _ in poster.posts] == [sayd.SITE_DIGEST_ACK]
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
