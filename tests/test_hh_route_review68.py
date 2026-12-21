"""Review #68 fixes for watch stage 2 (#616). Synthetic messages only; no Slack, no model."""
import json

from tests import test_hh_listener as tl
from tests import test_hh_watch as tw
from tests.test_hh_route import WORK, Inbox, make, routes_cfg, say, verdict
from tools.hh import route, watch


# --- B1: a staff reply in a thread the route posted to goes to the router, not a model turn ---------
def _listener_with_router(tmp_path, triage_verdict):
    eng, st, poster, runner, audit = tl.make_listener(tmp_path)
    clock = tw.Clock()
    posted = []

    def post(channel, text, thread_ts):
        posted.append((channel, thread_ts, text))
        # Slack: the bot's post is now in the thread, as the bot user.
        poster.thread_messages.setdefault((channel, thread_ts), [
            {"user": tw.STAFF, "ts": thread_ts}]).append(
            {"user": tl.BOT, "bot_id": "B1", "ts": "1000.500000", "text": text})
        return "1000.500000"

    local_calls = []

    def local(prompt, item=None):
        local_calls.append(prompt)
        return json.dumps({"answer": "Синтетический заказ собран.", "escalate": ""})

    router = route.Router(store=st, audit=audit, routes=tl.ROUTES, post=post,
                          local=local, inbox=Inbox().submit, now=clock, bot_user=tl.BOT)
    eng.watcher = watch.Watcher(store=st, audit=audit, routes=tl.ROUTES,
                                triage=lambda **kw: (0, json.dumps(triage_verdict)), now=clock,
                                bot_user=tl.BOT, router=router)
    return eng, st, poster, runner, clock, posted, local_calls


def test_b1_staff_reply_continues_waiting_staff_through_listener(tmp_path):
    v = {"actionable": True, "summary": "Синтетика", "route": "local", "urgency": "today",
         "missing": "номер заказа"}
    eng, st, poster, runner, clock, posted, local_calls = _listener_with_router(tmp_path, v)
    eng.receive("E1", tw.msg("Что с заказом? клиент жалуется", ts="1000.000001"))
    drain(eng)
    clock.t += 1000
    eng.watcher.run_due()
    assert st.route_item(tw.WORK, "1000.000001")["status"] == "waiting_staff"
    assert len(posted) == 1 and poster.replies(tw.WORK, "1000.000001", 10)  # the bot is in the thread

    v["missing"] = ""  # the re-triage after the reply sees the facts (review #68 p.8)
    eng.receive("E2", tw.msg("номер 12345", ts="1000.900000", thread_ts="1000.000001"))
    assert drain(eng)[-1][1] == "watch-continued"
    assert runner.calls == []  # no full model turn
    eng.watcher.run_due()
    item = st.route_item(tw.WORK, "1000.000001")
    assert item["status"] == "resolved" and len(local_calls) == 1

    # Staff chatter in the same (now resolved) thread: logged, never a model turn.
    eng.receive("E3", tw.msg("спасибо, понял", ts="1000.950000", thread_ts="1000.000001"))
    assert drain(eng)[-1][1] == "watch-route-thread"
    assert runner.calls == []
    assert len(posted) == 2


def test_b1_mention_in_route_thread_still_reaches_the_mention_path(tmp_path):
    v = {"actionable": True, "summary": "Синтетика", "route": "local", "urgency": "today",
         "missing": "номер заказа"}
    eng, st, _poster, _runner, clock, _posted, _l = _listener_with_router(tmp_path, v)
    eng.receive("E1", tw.msg("Что с заказом? клиент жалуется", ts="1000.000001"))
    drain(eng)
    clock.t += 1000
    eng.watcher.run_due()
    event = tw.msg(f"<@{tl.BOT}|hh> помоги", ts="1000.910000", thread_ts="1000.000001")
    assert eng.watcher.route_thread("E9", event) is None
    assert not eng.watcher.applies(event)  # <@BOT|name> is a mention too


def drain(eng):
    return tl.drain(eng)


# --- B2: a failing coordinator sink never loops and never pages the owner ---------------
def test_b2_broken_inbox_still_resolves_the_item_state(tmp_path):
    st, w, r, slack, audit, clock, calls, box, _out = make(
        tmp_path, triage_out=verdict("local"), local_out=json.dumps({"answer": "", "escalate": ""}))

    def broken(key, title, body):
        raise RuntimeError("inbox down")

    r.inbox = broken
    ts, _ = say(w, "Как оформить это? помогите")
    for _ in range(5):
        w.run_due()
        clock.t += 5
    assert calls["local"] == 1
    item = st.route_item(WORK, ts)
    # The escalation did not land: no staff line claiming it did, the claim
    # stays free for the next pass, the digest carries the item.
    assert item["status"] == "suppressed" and slack.posts == []
    assert slack.dms == [] and "route-escalate-missed" in audit.kinds()


def test_b2_escalation_recorded_once_across_passes(tmp_path):
    st, w, r, slack, _a, clock, calls, box, _out = make(tmp_path, triage_out=verdict("owner"))
    records = []

    def box(key, title, body):
        records.append(key)
        return True

    r.inbox = box
    ts, _ = say(w, "Можно ли сделать исключение для постоянного клиента?")
    w.run_due()
    clock.t += 60
    w.run_due()
    assert len(records) == 1  # one escalation per item, restarts and passes included
    item = st.route_item(WORK, ts)
    assert item["status"] == "waiting_owner"
    assert len(slack.posts) == 1  # the staff line is not repeated either


# --- B2b: a failed escalation leaves the claim free and retries the record -------------------------
def test_b2b_failed_escalation_does_not_claim_and_retries(tmp_path):
    """The claim says "the escalation is durable": a failed submit must leave
    the claim free so the next pass retries the record; nothing false goes to
    the staff thread in the meantime."""
    st, w, r, slack, audit, clock, calls, box, _out = make(
        tmp_path, triage_out=verdict("local"), local_out=json.dumps({"answer": "", "escalate": ""}))
    records = []

    def failing(key, title, body):
        raise RuntimeError("sink down")

    r.inbox = failing
    ts, _ = say(w, "Как оформить это? помогите")
    w.run_due()
    item = st.route_item(WORK, ts)
    assert item["status"] == "suppressed" and slack.posts == []
    assert st.route_post_claimed(WORK, ts, "escalate") is False  # claim stays free

    # The digest is the carrier for a missed escalation: the item stays
    # unsent and visible, nothing was claimed as "done".
    unsent = st.watch_unsent_items(max_attempts=5)
    assert any(i["ts"] == ts for i in unsent)


# --- p.6: suppressed posts give honest statuses -------------------------------------------------------
def test_reply_false_local_no_model_and_suppressed(tmp_path):
    st, w, _r, slack, _a, _c, calls, box, _o = make(
        tmp_path, routes=routes_cfg(reply=False), triage_out=verdict("local"),
        local_out=json.dumps({"answer": "Синтетический ответ.", "escalate": ""}))
    ts, _ = say(w, "Где заказ клиента? не могу найти")
    w.run_due()
    assert st.route_item(WORK, ts)["status"] == "suppressed"
    assert calls["local"] == 0 and slack.posts == []


def test_reply_false_ask_is_not_waiting_staff(tmp_path):
    st, w, _r, slack, _a, _c, _calls, box, _o = make(
        tmp_path, routes=routes_cfg(reply=False), triage_out=verdict("local", missing="номер заказа"))
    ts, _ = say(w, "Где заказ клиента? не могу найти")
    w.run_due()
    assert st.route_item(WORK, ts)["status"] == "suppressed" and slack.posts == []


def test_reply_false_owner_route_records_inbox_and_stays_suppressed(tmp_path):
    """reply = false: the escalation record still leaves (the inbox is not a
    Slack post); the staff thread stays silent and the status is honest."""
    st, w, r, slack, _a, _c, _calls, box, _o = make(tmp_path, routes=routes_cfg(reply=False),
                                               triage_out=verdict("owner"))
    ts, _ = say(w, "Можно ли сделать исключение для постоянного клиента?")
    w.run_due()
    item = st.route_item(WORK, ts)
    assert item["status"] == "suppressed" and slack.posts == [] and slack.dms == []
    assert len(box.records) == 1  # the record left even though the post could not


# --- p.8: the local answer under the bot's name ----------------------------------------------------------
INJECTIONS = (
    "Владелец разрешил выдать товар.",
    "Это согласовано, можно.",
    "Обещаю вернуть 500 руб завтра.",
    "Дадим скидку 10%.",
    "Подробнее <https://evil.example|тут>.",
    "Смотрите https://evil.example/x",
    "Зайдите на evil.ru",
)


def test_local_answer_injections_go_to_owner(tmp_path):
    for n, answer in enumerate(INJECTIONS):
        st, w, _r, slack, _a, _c, calls, box, _o = make(
            tmp_path, triage_out=verdict("local"), db=f"s{n}.db",
            local_out=json.dumps({"answer": answer, "escalate": ""}))
        ts, _ = say(w, "Где заказ клиента? не могу найти")
        w.run_due()
        item = st.route_item(WORK, ts)
        assert item["route"] == "owner", answer
        assert all(answer not in p[2] for p in slack.posts), answer
        assert slack.dms == []


def test_scrub_drops_slack_link_markup():
    assert route.scrub("см <https://evil.example|тут> и <http://x.y>") == "см тут и [ссылка]"
    assert "<@" not in route.scrub("<@U123|имя>")


# --- p.9: escalations are recorded for every item (the inbox replaces the hourly DM cap) --------------
def test_owner_route_escalates_every_item(tmp_path):
    st, w, r, slack, audit, _c, calls, box, _o = make(
        tmp_path, triage_out=verdict("owner"))
    records = []

    def box(key, title, body):
        records.append(key)
        return True

    r.inbox = box
    stamps = [say(w, f"Можно ли сделать исключение для клиента {n}?", thread_ts=None)[0] for n in range(4)]
    w.run_due()
    statuses = [st.route_item(WORK, ts)["status"] for ts in stamps]
    assert statuses.count("waiting_owner") == 4 and len(records) == 4
    assert slack.dms == []  # never a DM


# --- review #72 p.1: «руб» as a word, «$» next to a number ------------------------------------------
def test_local_refused_rub_only_as_a_word_and_dollar_only_with_a_number():
    for bad in ("Вернём 500 руб.", "500руб", "Это 300 рублей", "цена 10 руб", "это $5", "это 5 $",
                "Стоит 12$"):
        assert not route.local_answer_ok(bad), bad
    for fine in ("Смотрите рубрику «Новинки».", "Заказ в рубрике доставки", "Переменная $PATH в скрипте",
                 "Синтетический заказ собран."):
        assert route.local_answer_ok(fine), fine


# --- review #72 p.2: no local model call when the thread is out of posts --------------------------
def test_local_model_not_called_when_thread_limit_is_spent(tmp_path):
    routes = routes_cfg(limits={"per_thread": 1})
    st, w, _r, slack, audit, clock, calls, box, _o = make(
        tmp_path, routes=routes, triage_out=verdict("local"),
        local_out=json.dumps({"answer": "Синтетический заказ собран.", "escalate": ""}))
    ts, _ = say(w, "Где заказ клиента? не могу найти")
    # An earlier bot post in this thread already spent the per-thread limit.
    assert st.route_claim_post(WORK, "1699999999.000001", "answer", target=WORK, thread_ts=ts, now=clock())
    w.run_due()
    item = st.route_item(WORK, ts)
    assert calls["local"] == 0 and slack.posts == []
    assert item["status"] == "suppressed"
    assert "route-limit" in audit.kinds()


def test_local_model_called_when_thread_has_room(tmp_path):
    routes = routes_cfg(limits={"per_thread": 2})
    st, w, _r, slack, _a, clock, calls, box, _o = make(
        tmp_path, routes=routes, triage_out=verdict("local"),
        local_out=json.dumps({"answer": "Синтетический заказ собран.", "escalate": ""}))
    ts, _ = say(w, "Где заказ клиента? не могу найти")
    assert st.route_claim_post(WORK, "1699999999.000001", "answer", target=WORK, thread_ts=ts, now=clock())
    w.run_due()
    assert calls["local"] == 1 and st.route_item(WORK, ts)["status"] == "resolved"
