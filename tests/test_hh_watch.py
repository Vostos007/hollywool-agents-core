"""Watch mode (owner decision 26.11.2026): H_H observes working channels, never answers there.

All message texts here are synthetic. The listener decisions are real;
Slack, the triage model and the sink are fakes.
"""
import io
import json

import pytest

from tools.hh import catchup, hh_queue, watch
from tools.hh import store as store_mod

from tests.test_hh_listener import BOT, OWNER, ROUTES, drain, make_listener

WORK = "C0WORK0001"      # a watched working channel (all_member_channels)
CODES = sorted(watch.settings(ROUTES).exclude)[0]  # excluded, never read
INTAKE = ROUTES["intake"]["channels"][0]
STAFF = "U0STAFF001"
CFG = watch.settings(ROUTES)


class FakeTriage:
    def __init__(self, verdict=None, rc=0):
        self.calls = []
        self.verdict = verdict if verdict is not None else {
            "actionable": True, "summary": "Касса не печатает чек", "route": "orca-bus", "urgency": "now"}
        self.rc = rc

    def __call__(self, *, prompt, model):
        self.calls.append((prompt, model))
        return self.rc, json.dumps({"result": json.dumps(self.verdict, ensure_ascii=False)})


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def msg(text, *, channel=WORK, ts="1000.000001", user=STAFF, **over):
    event = {"type": "message", "channel": channel, "channel_type": "channel", "ts": ts,
             "user": user, "text": text}
    event.update(over)
    return event


def setup(tmp_path, *, triage=None, routes=None, digest=None, clock=None):
    eng, st, poster, runner, audit = make_listener(tmp_path, routes=routes)
    clock = clock or Clock()
    triage = triage or FakeTriage()
    eng.watcher = watch.Watcher(store=st, audit=audit, routes=routes or ROUTES, triage=triage,
                                now=clock, bot_user=BOT, digest=digest)
    return eng, st, poster, runner, audit, triage, clock


def no_slack_writes(poster):
    return poster.posts == [] and poster.reactions == [] and poster.updates == []


# --- config ---------------------------------------------------------------------
def test_shipped_config_watches_all_member_channels_with_owner_exclusions():
    assert CFG.enabled and CFG.all_member_channels
    assert CFG.exclude == set(ROUTES["watch"]["exclude"]) and len(CFG.exclude) >= 1
    assert CFG.sink_mode == "coordinator_inbox" and CFG.model == "haiku"
    assert CFG.watches(WORK)
    assert not CFG.watches(CODES) and not CFG.watches(INTAKE) and not CFG.watches("D0DM00001")


def test_broken_exclude_turns_the_whole_mode_off():
    routes = dict(ROUTES, watch=dict(ROUTES["watch"], exclude=["not-an-id"]))
    assert not watch.settings(routes).enabled
    assert not watch.settings({}).enabled


# --- classifier on synthetic messages ---------------------------------------------
@pytest.mark.parametrize("text", [
    "Кто может подменить завтра?",
    "Помогите, терминал не работает",
    "Ошибка при оплате картой",
    "Срочно нужна пряжа артикул 123 на витрину",
    "Можно ли вернуть товар без чека",
    "Клиент жалуется на доставку",
    "Синей пряжи нет в наличии",
    "Я сломала сканер",
    f"<@{OWNER}> посмотри",
])
def test_classifier_candidates(text):
    assert watch.classify(msg(text), CFG, ROUTES, BOT) == "candidate"


@pytest.mark.parametrize("text", ["Пришла поставка, разложила по полкам", "Ушла на обед до двух"])
def test_classifier_plain_info_is_log(text):
    assert watch.classify(msg(text), CFG, ROUTES, BOT) == "log"


@pytest.mark.parametrize("text", [
    "Выручка: 12 345 ₽\nЧеки: 42\nСредний чек: 293,9 ₽\nВозвраты - 0",
    "Отчет за 25.11\nвсё по плану, вопросы?",
    "План на 26/11 для розницы",
])
def test_template_reports_are_log_by_form(text):
    assert watch.classify(msg(text), CFG, ROUTES, BOT) == "log"


@pytest.mark.parametrize("event", [
    msg("Ошибка?", bot_id="B0BOT"),
    msg("Ошибка?", app_id="A0APP"),
    msg("Ошибка?", bot_profile={"id": "B1"}),
    msg("Ошибка?", subtype="channel_join"),
    msg("спасибо"),
    msg("👍"),
    msg(":tada: :tada:"),
    msg(""),
    msg("Ошибка?", user=BOT),
])
def test_classifier_skips_bots_service_and_small_talk(event):
    assert watch.classify(event, CFG, ROUTES, BOT) == "skip"


def test_feed_channel_is_skipped():
    routes = dict(ROUTES, watch=dict(ROUTES["watch"], feeds=[WORK]))
    assert watch.classify(msg("Ошибка?"), watch.settings(routes), routes, BOT) == "skip"


def test_attachment_with_text_is_a_candidate():
    assert watch.classify(msg("вот фото полки", files=[{"id": "F1"}]), CFG, ROUTES, BOT) == "candidate"


# --- the listener never writes to Slack from a watch channel --------------------------
@pytest.mark.parametrize("text", ["Кто может помочь?", "Обычная заметка", "спасибо", "Выручка: 1\nЧеки: 2\nВозвраты: 0"])
def test_watch_channel_never_posts(tmp_path, text):
    eng, st, poster, runner, audit, triage, clock = setup(tmp_path)
    eng.receive("E1", msg(text))
    drain(eng)
    clock.t += 1000
    eng.watcher.run_due()
    assert no_slack_writes(poster)
    assert runner.calls == []
    assert st.queue_length("general") == 0
    assert text not in repr(audit.records)  # the audit never carries staff text


def test_candidate_is_queued_after_triage_without_any_post(tmp_path):
    eng, st, poster, runner, audit, triage, clock = setup(tmp_path)
    eng.receive("E1", msg("Касса не печатает чек, что делать?"))
    assert drain(eng) == [("E1", "watch-candidate")]
    assert eng.watcher.run_due() == 0  # the batch window is still open
    clock.t += 1000
    assert eng.watcher.run_due() == 1
    items = st.watch_queue_items()
    assert len(items) == 1
    item = items[0]
    assert item["who"] == STAFF and item["channel"] == WORK and item["urgency"] == "now"
    assert item["permalink"] == f"https://slack.com/archives/{WORK}/p1000000001"
    assert no_slack_writes(poster)
    assert audit.records[-1][0] == "watch-queued"


def test_not_actionable_goes_to_audit_only(tmp_path):
    eng, st, poster, _r, audit, _t, clock = setup(tmp_path, triage=FakeTriage({"actionable": False}))
    eng.receive("E1", msg("Кто может?"))
    drain(eng)
    clock.t += 1000
    eng.watcher.run_due()
    assert st.watch_queue_items() == [] and st.watch_pending_rows() == []
    assert audit.records[-1][0] == "watch-not-actionable"


def test_batch_in_thread_is_one_triage_call(tmp_path):
    eng, st, poster, _r, _a, triage, clock = setup(tmp_path)
    for i in range(3):
        eng.receive(f"E{i}", msg(f"Ошибка номер {i}?", ts=f"1000.00000{i + 2}", thread_ts="1000.000001"))
        clock.t += 10
    drain(eng)
    clock.t += 1000
    assert eng.watcher.run_due() == 1
    assert len(triage.calls) == 1 and triage.calls[0][1] == "haiku"
    assert len(st.watch_queue_items()) == 1
    assert no_slack_writes(poster)


def test_triage_failure_retries_then_drops_without_posting(tmp_path):
    eng, st, poster, _r, audit, triage, clock = setup(tmp_path, triage=FakeTriage(rc=1))
    eng.receive("E1", msg("Ошибка?"))
    drain(eng)
    clock.t += 1000
    for _ in range(watch.TRIAGE_MAX_ATTEMPTS):
        eng.watcher.run_due()
    assert st.watch_pending_rows() == [] and st.watch_queue_items() == []
    assert audit.records[-1][0] == "watch-triage-failed"
    assert no_slack_writes(poster)


def test_queue_has_no_duplicates_after_restart(tmp_path):
    eng, st, poster, _r, _a, triage, clock = setup(tmp_path)
    eng.receive("E1", msg("Ошибка?"))
    drain(eng)
    # Restart: a fresh store on the same file, the catch-up copy of the message arrives.
    st2 = store_mod.Store(tmp_path / "state.db")
    eng.store = st2
    eng.watcher.store = st2
    eng.receive("catchup:C0WORK0001:1000.000001", msg("Ошибка?"))
    assert drain(eng) == [("catchup:C0WORK0001:1000.000001", "duplicate")]
    clock.t += 1000
    eng.watcher.run_due()
    item = {"channel": WORK, "ts": "1000.000001", "who": STAFF, "summary": "x", "permalink": "",
            "route": "owner", "urgency": "later"}
    assert st2.watch_settle([], item, now=1.0) is False  # a second settle never duplicates
    assert len(st2.watch_queue_items()) == 1
    assert len(triage.calls) == 1


def test_excluded_channel_is_never_read(tmp_path):
    eng, st, poster, _r, audit, triage, clock = setup(tmp_path)
    eng.receive("E1", msg("Код 123456, ошибка?", channel=CODES))
    assert drain(eng) == [("E1", "ignored")]
    clock.t += 1000
    eng.watcher.run_due()
    assert triage.calls == [] and st.watch_pending_rows() == [] and st.watch_queue_items() == []
    assert "123456" not in repr(audit.records)


# --- the old paths are unchanged ------------------------------------------------------
def test_intake_still_queues_a_turn(tmp_path):
    eng, st, poster, runner, _a, triage, _c = setup(tmp_path)
    eng.receive("E1", msg("Не начислились баллы", channel=INTAKE))
    assert drain(eng) == [("E1", "queued")]
    assert st.queue_length("loyalty-intake") == 1 and triage.calls == []


def test_dm_still_queues_a_turn(tmp_path):
    eng, st, _p, _r, _a, triage, _c = setup(tmp_path)
    eng.receive("E1", msg("Ошибка?", channel="D0DM00001", channel_type="im"))
    assert drain(eng) == [("E1", "queued")]
    assert st.queue_length("general") == 1 and triage.calls == []


def test_mention_in_watch_channel_is_answered_as_before(tmp_path):
    eng, st, _p, _r, _a, _t, _c = setup(tmp_path)
    eng.receive("E1", msg(f"<@{BOT}> ошибка?", type="app_mention"))
    assert drain(eng) == [("E1", "queued")]
    eng.receive("E2", msg(f"<@{BOT}> ошибка?"))  # its plain copy is not a watch candidate
    assert drain(eng)[0][1] != "watch-candidate"
    assert st.watch_pending_rows() == []


def test_follow_up_in_a_bot_thread_keeps_the_thread_path(tmp_path):
    eng, st, _p, _r, _a, _t, _c = setup(tmp_path)
    st.remember_thread(WORK, "900.000001", "general", trigger_ts="900.000001")
    eng.receive("E1", msg("а ещё ошибка?", ts="1000.000001", thread_ts="900.000001"))
    assert drain(eng) == [("E1", "queued")]
    assert st.watch_pending_rows() == []


def test_follow_up_for_another_person_in_a_bot_thread_calls_no_model(tmp_path):
    eng, st, poster, runner, _a, triage, clock = setup(tmp_path)
    st.remember_thread(WORK, "900.000001", "general", trigger_ts="900.000001")
    text = "<@U0AGHT3CMGC> помоги, ошибка, не работает скидка?"
    eng.receive("E1", msg(text, ts="1000.000001", thread_ts="900.000001"))
    assert drain(eng) == [("E1", "not-model")]
    clock.t += 1000
    eng.watcher.run_due()
    assert triage.calls == [] and st.watch_pending_rows() == [] and st.watch_queue_items() == []
    assert runner.calls == [] and no_slack_writes(poster)
    # Outside the bot's threads watch mode still observes the same words.
    eng.receive("E2", msg(text, ts="1000.000002", thread_ts="800.000001"))
    assert drain(eng) != [("E2", "not-model")]
    assert len(st.watch_pending_rows()) == 1


# --- the sink -----------------------------------------------------------------------
def _digest(st, audit, clock, sent, mode):
    from tools.hh import digest as digest_mod
    routes = {"watch": {"sink": {"mode": mode}}}
    return digest_mod.Digest(store=st, audit=audit, send=lambda text: sent.append(text) or True,
                             routes=lambda: routes, now=clock)


def test_sink_none_sends_nothing(tmp_path):
    sent = []
    eng, st, poster, _r, audit, _t, clock = setup(tmp_path)
    eng.watcher.digest = _digest(st, audit, clock, sent, "none")
    eng.receive("E1", msg("Ошибка?"))
    drain(eng)
    clock.t += 1000
    eng.watcher.run_due()
    assert len(st.watch_queue_items()) == 1
    assert eng.watcher.digest_tick() == 0
    assert sent == [] and no_slack_writes(poster)


def test_owner_digest_sends_now_items_at_once_and_marks_them(tmp_path):
    sent = []
    eng, st, poster, _r, audit, _t, clock = setup(tmp_path)
    eng.watcher.digest = _digest(st, audit, clock, sent, "owner_dm_digest")
    eng.receive("E1", msg("Ошибка?"))
    drain(eng)
    clock.t += 1000
    eng.watcher.run_due()
    assert len(sent) == 1
    assert f"<#{WORK}>" in sent[0] and f"<@{STAFF}>" in sent[0] and "orca-bus" in sent[0]
    assert eng.watcher.digest_tick() == 0  # nothing new
    assert no_slack_writes(poster)  # the digest goes through the sender only


# --- catch-up -----------------------------------------------------------------------
class HistoryPoster:
    def __init__(self, members):
        self.members = members
        self.calls = []

    def member_channels(self):
        return list(self.members)

    def history(self, channel, oldest, latest, limit, cursor=None):
        self.calls.append((channel, float(oldest)))
        return [], None

    def replies(self, *a, **k):
        return [], None


class NullAudit:
    def record(self, *a, **k):
        pass


def test_catchup_covers_watch_channels_from_the_enabled_mark(tmp_path):
    st = store_mod.Store(tmp_path / "state.db")
    mark = st.watch_enabled_at(now=8_500.0)
    poster = HistoryPoster([WORK, CODES, INTAKE])
    cu = catchup.CatchUp(store=st, audit=NullAudit(), poster=poster, routes=ROUTES,
                         handle=lambda *a: "inboxed", bot_user=BOT, now=lambda: 9_000.0)
    cu.run_pass()
    channels = {c for c, _ in poster.calls}
    assert WORK in channels and INTAKE in channels and CODES not in channels
    oldest = dict(poster.calls)[WORK]
    assert oldest >= mark  # never older than the moment watch mode was enabled
    assert dict(poster.calls)[INTAKE] < mark  # intake keeps its own window


# --- hh-queue -----------------------------------------------------------------------
def test_hh_queue_reads_open_items_read_only(tmp_path):
    st = store_mod.Store(tmp_path / "state.db")
    st.watch_settle([], {"channel": WORK, "ts": "1.000001", "who": STAFF, "summary": "Нужна помощь",
                         "permalink": "https://slack.com/archives/x", "route": "owner", "urgency": "today"},
                    now=1_000.0)
    out = io.StringIO()
    assert hh_queue.main(["--json", "--db", str(tmp_path / "state.db")], out=out) == 0
    assert json.loads(out.getvalue())[0]["summary"] == "Нужна помощь"
    out = io.StringIO()
    assert hh_queue.main(["--since", "1h", "--db", str(tmp_path / "state.db")], out=out, now=10_000.0) == 0
    assert out.getvalue() == ""
    out = io.StringIO()
    assert hh_queue.main(["--db", str(tmp_path / "missing.db")], out=out) == 0 and out.getvalue() == ""
    assert not (tmp_path / "missing.db").exists()


def test_parse_verdict_validates_and_masks():
    assert watch.parse_verdict("мусор") is None
    assert watch.parse_verdict('{"actionable": false}') == {"actionable": False}
    verdict = watch.parse_verdict('{"actionable": true, "summary": "карта 4111 1111 1111 1111", '
                                  '"route": "bogus", "urgency": "never"}')
    assert verdict["route"] == "owner" and verdict["urgency"] == "today"
    assert "4111 1111 1111 1111" not in verdict["summary"]


# --- review #68: narrower candidates, day limit, durable failures, own thread ---------
@pytest.mark.parametrize("text", [
    "Кто сегодня на смене?",
    "Нужно занести коробки в склад",
    "Надо будет обсудить график",
    "Обед в час?",
])
def test_bare_question_or_need_is_not_a_candidate(text):
    assert watch.classify(msg(text), CFG, ROUTES, BOT) == "log"


@pytest.mark.parametrize("text", [
    "Подскажите, где новые бирки?",
    "Нужно срочно поменять ценник",
    "Касса не печатает чек",
    "Клиенту не пришли баллы, надо разобраться",
])
def test_question_with_a_problem_or_request_is_a_candidate(text):
    assert watch.classify(msg(text), CFG, ROUTES, BOT) == "candidate"


def test_day_limit_writes_untriaged_without_a_model(tmp_path):
    routes = dict(ROUTES, watch=dict(ROUTES["watch"], limits={"triage_per_day": 1}))
    eng, st, poster, _r, audit, triage, clock = setup(tmp_path, routes=routes)
    eng.watcher._day = lambda: "2026-11-26"
    eng.receive("E1", msg("Ошибка в кассе", ts="1000.000001"))
    eng.receive("E2", msg("Касса не печатает", ts="1000.000002", user="U0STAFF002"))
    drain(eng)
    clock.t += 1000
    assert eng.watcher.run_due() == 2
    assert len(triage.calls) == 1  # the second batch is over the day's budget
    items = st.watch_queue_items()
    assert sorted(item["route"] for item in items) == ["orca-bus", "untriaged"]
    untriaged = next(item for item in items if item["route"] == "untriaged")
    assert "Касса" not in untriaged["summary"]  # no staff text, code-built
    assert any(rec[0] == "watch-untriaged" for rec in audit.records)
    assert no_slack_writes(poster)


def test_default_day_limit_is_60_and_broken_is_zero():
    assert CFG.triage_per_day == 60
    broken = dict(ROUTES, watch=dict(ROUTES["watch"], limits={"triage_per_day": "x"}))
    assert watch.settings(broken).triage_per_day == 0


def test_triage_failure_count_survives_restart(tmp_path):
    eng, st, poster, _r, audit, triage, clock = setup(tmp_path, triage=FakeTriage(rc=1))
    eng.receive("E1", msg("Ошибка в кассе"))
    drain(eng)
    clock.t += 1000
    for _ in range(watch.TRIAGE_MAX_ATTEMPTS - 1):
        eng.watcher.run_due()
    assert len(st.watch_pending_rows()) == 1
    # Restart: a fresh store and watcher on the same state.db.
    st2 = store_mod.Store(tmp_path / "state.db")
    w2 = watch.Watcher(store=st2, audit=audit, routes=ROUTES, triage=triage, now=clock, bot_user=BOT)
    w2.run_due()
    assert len(triage.calls) == watch.TRIAGE_MAX_ATTEMPTS  # not reset by the restart
    assert st2.watch_pending_rows() == []
    assert audit.records[-1][0] == "watch-triage-failed"


def test_triage_runs_off_the_inbox_worker(tmp_path):
    import threading

    gate = threading.Event()
    started = threading.Event()

    class SlowTriage(FakeTriage):
        def __call__(self, *, prompt, model):
            started.set()
            gate.wait(10)
            return super().__call__(prompt=prompt, model=model)

    eng, st, poster, runner, _a, triage, clock = setup(tmp_path, triage=SlowTriage())
    eng.receive("E1", msg("Ошибка в кассе"))
    drain(eng)
    clock.t += 1000
    eng.start_processor()
    try:
        assert started.wait(5)  # triage is running (and blocked) in hh-watch
        # A DM arrives while triage hangs: the inbox worker still queues its turn.
        eng.receive("D1", {"type": "message", "channel_type": "im", "channel": "D0DM00001",
                           "ts": "2000.000001", "user": STAFF, "text": "вопрос в личку"})
        eng.wake()
        import time
        deadline = time.time() + 5
        while time.time() < deadline and not runner.calls:
            time.sleep(0.05)
        assert runner.calls, "the DM waited for the triage call"
    finally:
        gate.set()
        eng.stop_processor()
