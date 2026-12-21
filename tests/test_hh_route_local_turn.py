"""Review #68 p.4 for #616: the watch router's `local` answer is a registered read-only report turn.

p.8 (the second staff question) lives here too.
Synthetic data only; no Slack, no model (a fake claude, a fake day read)."""
import json
import threading
import time
from pathlib import Path

from tests import test_hh_listener as tl
from tests import test_hh_watch as tw
from tests.test_hh_route_review68 import drain
from tests.test_hh_turns import AuditSpy, FakePoster
from tools.hh import dayread, listener, orchestrator, route, sayd, turns, watch
from tools.hh import store as store_mod

HH_DIR = str(Path(orchestrator.__file__).resolve().parent)


class ReadPoster(FakePoster):
    history = replies = None  # the fake day read never calls Slack


class TurnClaude:
    """A fake claude that, inside the turn, checks the registration and calls hh-read / hh-say."""

    def __init__(self, store, answer="Синтетический заказ собран."):
        self.store = store
        self.answer = answer
        self.calls = []
        self.seen = {}

    def __call__(self, **kw):
        self.calls.append(kw)
        env = kw["env"]
        turn_id = env["HH_TURN_ID"]
        self.seen["env_names"] = {n for n in ("HH_TURN_ID", "HH_SAY_SOCKET", "HH_TURN_DIR", "PYTHONPATH",
                                              "ALLOW_HEADLESS_AGENT") if env.get(n)}
        self.seen["path_has_hh"] = env.get("PATH", "").split(":")[0] == HH_DIR
        self.seen["info"] = self.store.turn_info(turn_id)
        # hh-read and hh-say go through the listener's socket handler with the turn id.
        self.seen["read"] = sayd.handle_request(self.store, ReadPoster(), tl.OWNER, None,
                                                {"turn_id": turn_id, "read_day": "2026-11-26"})
        self.seen["say"] = sayd.handle_request(self.store, FakePoster(), tl.OWNER, None,
                                               {"turn_id": turn_id, "text": "сам отвечу в тред"})
        self.seen["ticket_dest"] = sayd.resolve(self.store, turn_id, None, False)
        return 0, json.dumps({"result": json.dumps({"answer": self.answer, "escalate": ""},
                                                   ensure_ascii=False)}), ""


def _runner(tmp_path, claude_factory):
    st = store_mod.Store(tmp_path / "state.db")
    claude = claude_factory(st)
    runner = turns.TurnRunner(
        store=st, audit=AuditSpy(), poster=FakePoster(), state_dir=tmp_path, claude=claude,
        replies=lambda channel, ts, limit, cursor=None: [], now=lambda: 1000.0, day=lambda: "2026-11-26",
        bot_user=tl.BOT, socket_path=str(tmp_path / "hh-say.sock"))
    return st, runner, claude


def _fake_day(monkeypatch):
    reads = []

    def collect_day(history, replies, channel, day, bot_user, budget):
        reads.append((channel, day))
        return {"block": "UNTRUSTED синтетика", "threads": [], "roots": 1, "replies": 0, "truncated": False}

    monkeypatch.setattr(dayread, "collect_day", collect_day)
    return reads


def test_local_turn_is_a_registered_read_only_report_turn(tmp_path, monkeypatch):
    reads = _fake_day(monkeypatch)
    st, runner, claude = _runner(tmp_path, TurnClaude)
    raw = runner.local_turn("PROMPT", channel=tw.WORK, thread_ts="1000.000001", who=tw.STAFF, timeout=77)

    assert route.parse_local(raw).answer == "Синтетический заказ собран."
    (call,) = claude.calls
    # The same mechanism as a report turn: env names (never values), report tools and model.
    assert claude.seen["env_names"] == {"HH_TURN_ID", "HH_SAY_SOCKET", "HH_TURN_DIR", "PYTHONPATH",
                                        "ALLOW_HEADLESS_AGENT"}
    assert claude.seen["path_has_hh"]
    assert "SLACK_BOT_TOKEN" not in call["env"] and "SLACK_APP_TOKEN" not in call["env"]
    assert call["authority"] == "report" and call["model"] == orchestrator.model_for("report")
    assert call["timeout"] == 77 and call["first"] is True
    # Registered while it ran: an open report turn whose only target is the item's thread.
    info = claude.seen["info"]
    assert info["authority"] == "report" and not info["closed"]
    assert info["profile"] == sayd.WATCH_LOCAL_PROFILE
    assert info["targets"] == [[tw.WORK, "1000.000001", tw.STAFF]]
    # hh-read reads the item's channel; hh-say / hh-ticket are refused (the router posts).
    assert claude.seen["read"]["ok"] is True and reads == [(tw.WORK, "2026-11-26")]
    assert claude.seen["say"] == {"ok": False} and claude.seen["ticket_dest"] is None
    # Closed after the turn, the turn dir is gone.
    turn_id = call["env"]["HH_TURN_ID"]
    assert st.turn_info(turn_id)["closed"]
    assert not Path(call["turn_dir"]).exists()


def test_local_turn_failure_is_empty_and_closes_the_turn(tmp_path):
    seen = {}

    def factory(st):
        def boom(**kw):
            seen["turn_id"] = kw["env"]["HH_TURN_ID"]
            raise TimeoutError
        return boom

    st, runner, _ = _runner(tmp_path, factory)
    assert runner.local_turn("P", channel=tw.WORK, thread_ts="1.0") == ""
    assert st.turn_info(seen["turn_id"])["closed"]


def test_watch_router_local_uses_the_turn_runner_with_the_config_timeout(tmp_path):
    routes = dict(tl.ROUTES)
    routes["watch"] = dict(routes["watch"], local_timeout_s=123)
    assert route.settings(routes).local_timeout_s == 123
    bad = dict(routes, watch=dict(routes["watch"], local_timeout_s="x"))
    assert route.settings(bad).local_timeout_s == route.LOCAL_TIMEOUT_S

    class Runner:
        def __init__(self):
            self.calls = []

        def local_turn(self, prompt, **kw):
            self.calls.append((prompt, kw))
            return "{}"

    fake = Runner()
    st = store_mod.Store(tmp_path / "state.db")
    router = listener._watch_router(st, AuditSpy(), object(), routes, tmp_path, tl.BOT, fake)
    item = {"channel": tw.WORK, "thread_ts": "1000.000001", "who": tw.STAFF}
    assert router.local("PROMPT", item) == "{}"
    assert fake.calls == [("PROMPT", {"channel": tw.WORK, "thread_ts": "1000.000001", "who": tw.STAFF,
                                      "timeout": 123})]
    # No turn runner: no local answer (the item goes to the owner), never a bare claude call.
    assert listener._watch_router(st, AuditSpy(), object(), routes, tmp_path, tl.BOT).local("P", item) == ""


def test_local_turn_runs_off_the_inbox_worker(tmp_path):
    """The local turn runs in hh-watch: a DM is queued while it hangs."""
    eng, st, _poster, runner, audit = tl.make_listener(tmp_path)
    clock = tw.Clock()
    gate, started = threading.Event(), threading.Event()

    def local(prompt, item):
        started.set()
        gate.wait(10)
        return json.dumps({"answer": "Синтетический ответ.", "escalate": ""})

    router = route.Router(store=st, audit=audit, routes=tl.ROUTES, post=lambda c, t, th: "9.1",
                          local=local,
                          now=clock, bot_user=tl.BOT)
    v = {"actionable": True, "summary": "Синтетика", "route": "local", "urgency": "today", "missing": ""}
    eng.watcher = watch.Watcher(store=st, audit=audit, routes=tl.ROUTES,
                                triage=lambda **kw: (0, json.dumps(v)), now=clock, bot_user=tl.BOT,
                                router=router)
    eng.receive("E1", tw.msg("Что с заказом? клиент жалуется", ts="1000.000001"))
    drain(eng)
    clock.t += 1000
    eng.start_processor()
    try:
        assert started.wait(5)  # the local turn is running (and blocked) in hh-watch
        eng.receive("D1", {"type": "message", "channel_type": "im", "channel": "D0DM00001",
                           "ts": "2000.000001", "user": tw.STAFF, "text": "вопрос в личку"})
        eng.wake()
        deadline = time.time() + 5
        while time.time() < deadline and not runner.calls:
            time.sleep(0.05)
        assert runner.calls, "the DM waited for the local turn"
    finally:
        gate.set()
        eng.stop_processor()
    assert st.route_item(tw.WORK, "1000.000001")["status"] == "resolved"


# --- review #68 p.8: after a staff reply the item passes triage again -----------------------------
def _waiting_staff(tmp_path, routes=None):
    from tests.test_hh_route import make, say, verdict

    st, w, router, slack, audit, clock, calls, box, out = make(
        tmp_path, routes=routes, triage_out=verdict("local", missing="номер заказа"),
        local_out=json.dumps({"answer": "Синтетический заказ собран.", "escalate": ""}))
    triaged = []
    real = w.triage

    def counting(**kw):
        triaged.append(kw["prompt"])
        return real(**kw)

    w.triage = counting
    ts, _ = say(w, "Что с заказом? клиент жалуется")
    w.run_due()
    assert st.route_item(tw.WORK, ts)["status"] == "waiting_staff" and len(triaged) == 1
    return st, w, slack, audit, calls, out, ts, triaged, say, verdict


def test_staff_reply_is_triaged_again_and_a_second_question_is_asked(tmp_path):
    st, w, slack, audit, calls, out, ts, triaged, say, verdict = _waiting_staff(tmp_path)
    out["v"] = verdict("local", missing="фото чека")
    assert say(w, "номер 12345", thread_ts=ts)[1] == "watch-continued"
    w.run_due()
    item = st.route_item(tw.WORK, ts)
    assert len(triaged) == 2 and "номер 12345" in triaged[1]  # the reply is in the new triage
    assert item["status"] == "waiting_staff" and item["asks"] == 2
    assert len(slack.posts) == 2 and "фото чека" in slack.posts[1][2]
    assert calls["local"] == 0
    # A third gap is never asked: at most two questions, the route goes on.
    out["v"] = verdict("local", missing="ссылка на заказ")
    say(w, "вот фото", thread_ts=ts)
    w.run_due()
    item = st.route_item(tw.WORK, ts)
    assert len(triaged) == 3 and item["status"] == "resolved" and calls["local"] == 1
    assert len(slack.posts) == 3 and slack.posts[-1][2].endswith("Если непонятно, просто напишите сюда.")


def test_staff_reply_with_the_facts_continues_the_route(tmp_path):
    st, w, slack, audit, _calls, out, ts, triaged, say, verdict = _waiting_staff(tmp_path)
    out["v"] = verdict("local", missing="")
    say(w, "номер 12345", thread_ts=ts)
    w.run_due()
    item = st.route_item(tw.WORK, ts)
    assert len(triaged) == 2 and item["status"] == "resolved" and item["asks"] == 1
    assert "route-retriaged" in [k for k, _ in audit.records]
    w.run_due()
    assert len(triaged) == 2  # triaged once per reply, not per pass


def test_retriage_respects_triage_per_day(tmp_path):
    from tests.test_hh_route import routes_cfg

    st, w, slack, audit, _calls, out, ts, triaged, say, verdict = _waiting_staff(
        tmp_path, routes=routes_cfg(limits={"triage_per_day": 1}))
    out["v"] = verdict("local", missing="фото чека")
    say(w, "номер 12345", thread_ts=ts)
    w.run_due()
    item = st.route_item(tw.WORK, ts)
    # Over the day's budget: no model call, no second question, the route goes on.
    assert len(triaged) == 1 and "watch-retriage-limit" in [k for k, _ in audit.records]
    assert item["status"] == "resolved" and len(slack.posts) == 2
