"""Quiet-useful rules for H_H (owner complaint 13.12.2026, #1213).

The bot must not irritate people, but be really useful. Five failure
classes, one file of failing-first tests (Given/When/Then names the class):

1. (Owner thread replies — prompt-only, no listener rule.)
2. Filler / echo posts: prompts forbid polite nothings; prefilter stays on main ack list.
3. Asking staff for data the tools give: the prompts the bot actually loads
   must carry the tool-first / no-internal-ids / say-unknown-once rules.
4. System notices never in staff threads: isolation and worker-stuck
   notices are recorded in the COORDINATOR INBOX as ONE record per episode
   (17.12.2026: never a DM to the owner), never into the staff thread;
   the `work-isolation` audit record fires once per state change,
   not on every 15 s tick.
5. Claiming work it does not do: while work runs are paused, replies must
   not promise a fix the queue will not run — say plainly that the case
   was handed off for work, once (the bus stub line, and the prompt rule).
6. Narrating its own silence (r4, live noise in site-intake): a
   «no reply needed / already answered / no ticket» outcome is a STRUCTURAL
   verdict the code checks (an explicit flag of the watch local turn), never
   a phrase the model writes into the post — zero chat.postMessage to the
   channel or thread, audit only, one «Решено» line in the owner digest.
7. The runner fallback (r5, live noise 13.12 12:20/12:48 MSK): a turn that
   ends WITHOUT hh-say posts NOTHING — the model's final narration text
   («В тред ничего не отправил: …») never reaches Slack. To answer, the
   model calls hh-say; to stay silent, it just ends the turn. The failure
   path (a failed turn still gets its notice and a retry) and the hh-say
   path (one answer, no runner re-post) are unchanged.
"""
import json
import re
import shutil
import socket

import pytest

from tools.hh import digest, hh_say, sayd
from tools.hh import route as route_mod
from tools.hh import turns as turns_mod
from tools.hh.routing import SITE_INTAKE_CHANNEL
from tools.hh.turns import PROMPT_DIR
from tests.test_hh_turns import FakeClaude as TurnClaude
from tests.test_hh_turns import event as turn_event
from tests.test_hh_turns import make as make_turns

from tests.test_hh_listener import (
    BOT, OWNER, AuditSpy, FakePoster, make_listener,
)
from tests.test_hh_prefilter import reply_event, served_thread
from tests.test_hh_route import WORK, make as make_route, run, say, verdict
from tests.test_hh_sayd import FakePoster as DmPoster
from tests.test_hh_ticket import INTAKE, FakeGh, admitted_store, create
from tests.test_hh_workrun import (
    FakeBundleGit, FakeLauncher, FailPreflight, fake_worker_user, make_dispatcher,
)
from tools.hh import workrun

TEMPLATES = ("general.md", "report.md")


def template(name: str) -> str:
    """The prompt text the bot actually loads (turns.PROMPT_DIR), with
    wrapping normalized so phrase asserts do not depend on line breaks."""
    text = (PROMPT_DIR / name).read_text(encoding="utf-8")
    return re.sub(r"\s+", " ", text)


def bullets(name: str) -> list[str]:
    """The prompt's logical bullets (r3 P2-d): a line starting a new bullet,
    header or paragraph opens a unit, indented lines continue it, wrapping
    normalized — so a contradicting instruction cannot hide below the
    phrase the old tests grep for."""
    units: list[str] = []
    for line in (PROMPT_DIR / name).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if line.startswith((" ", "\t")) and units:
            units[-1] += " " + line.strip()
        else:
            units.append(line.strip())
    return [re.sub(r"\s+", " ", unit) for unit in units]


def decide(eng, event, key="E1"):
    eng.receive(key, event)
    done = eng.process_one()
    assert done is not None
    return done[1]


class RecordingInbox:
    """The coordinator-inbox fake: records (key, title, body), counts attempts."""

    def __init__(self, fail_times: int = 0):
        self.records = []
        self.attempts = 0
        self.fail_times = fail_times

    def submit(self, key, title, body_lines):
        self.attempts += 1
        if self.attempts <= self.fail_times:
            raise RuntimeError("sink down")
        self.records.append((key, title, list(body_lines)))
        return True


# --- class 1 (cut S2): owner thread replies reach the model ------------


def test_r19_owner_shift_question_staff_number_reaches_model(tmp_path):
    """Given S2 cut: owner asks «Маша, ты сегодня на смене?» in a thread,
    When the only staff participant replies «12345», Then the message is
    queued for the model (main behaviour)."""
    eng, st, poster, runner, _audit = make_listener(tmp_path)
    st.remember_thread(INTAKE, "100.0", "loyalty-intake", trigger_ts="100.0")
    poster.thread_messages[(INTAKE, "100.0")] = [
        {"ts": "100.0", "user": "USTAFF1", "text": "клиент спрашивает про оплату"},
        {"ts": "100.1", "user": BOT, "text": "Пришлите номер заказа."},
        {"ts": "100.2", "user": OWNER, "text": "Маша, ты сегодня на смене?"},
    ]
    event = {"type": "message", "channel": INTAKE, "channel_type": "channel",
             "ts": "200.0", "thread_ts": "100.0", "user": "USTAFF1", "text": "12345"}
    assert eng.handle_envelope("E1", event) == "queued"
    assert st.queue_length("loyalty-intake") == 1 and runner.calls == ["loyalty-intake"]




# --- class 2: filler and echo posts ------------------------------------------


@pytest.mark.parametrize("text", ["Готово❓", "Работает :question:"])
def test_r19_question_style_acks_reach_the_model(tmp_path, text):
    """Given S1 cut: question/emoji acks reach the model like on main."""
    eng, st, poster, runner, _audit = make_listener(tmp_path)
    served_thread(st, poster, "Готово: баллы начислены.")
    assert decide(eng, reply_event(text)) == "queued"
    assert st.queue_length("loyalty-intake") == 1 and runner.calls == ["loyalty-intake"]





# --- class 3: asking staff for data the tools can give ------------------------










# --- class 4: owner-only system notices in staff threads ----------------------


def test_class4_isolation_notice_goes_to_owner_dm_not_staff_thread(tmp_path):
    """Given class 4 (owner-only system notices in staff threads): a queued
    work item and a failing isolation preflight, When the dispatcher ticks
    several times through the same outage, Then the notice never lands in
    the staff thread — the owner gets exactly ONE DM per episode, and the
    `work-isolation` audit record fires once per state change, not per
    15 s tick."""
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    poster = FakePoster()
    spy = AuditSpy()

    class Fail:
        def check(self, worker_user):
            return "state-readable"

    box = RecordingInbox()
    dispatcher, *_ = make_dispatcher(tmp_path, st=st, preflight=Fail(),
                                     poster=poster, audit=spy, inbox=box)
    for _ in range(3):  # several ticks of the same outage
        assert dispatcher.run_once() is True
    assert poster.posts == []  # never into the staff thread
    assert len(box.records) == 1  # ONE inbox record per outage, not per tick
    assert "изоляц" in box.records[0][2][0].casefold()
    assert OWNER not in box.records[0][2][0]  # no owner mention, no owner DM
    assert [k for k, _ in spy.records].count("work-isolation") == 1


def test_class4_isolation_audit_once_per_state_change_and_episode(tmp_path, monkeypatch):
    """Given class 4: the isolation outage detail changes and recovers,
    When the dispatcher keeps ticking, Then each STATE CHANGE (and each new
    episode) records `work-isolation` once — the same state ticking every
    15 s records nothing new (~5700 records a day was the complaint)."""
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    spy = AuditSpy()

    class Flip:
        def __init__(self):
            self.detail = "worker-uid"

        def check(self, worker_user):
            return self.detail

    pre = Flip()
    dispatcher, *_ = make_dispatcher(
        tmp_path, st=st, preflight=pre, audit=spy,
        launcher=FakeLauncher(raise_exc=RuntimeError("worker boundary down")))
    dispatcher.run_once()  # the episode begins (worker-uid)
    dispatcher.run_once()  # the same state: no new record
    pre.detail = "state-readable"  # the state CHANGED
    dispatcher.run_once()
    pre.detail = None  # recovery: the outage ends (the run fails, item requeues)
    dispatcher.run_once()
    pre.detail = "state-readable"  # a NEW episode after recovery
    dispatcher.run_once()
    assert [k for k, _ in spy.records].count("work-isolation") == 3


def test_class4_worker_stuck_notice_goes_to_owner_dm_not_staff_thread(tmp_path, monkeypatch):
    """Given class 4: the worker uid cannot be confirmed stopped, When the
    dispatcher notes the stuck slot, Then the notice goes to the owner DM
    once — the staff thread stays clean."""
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True

    class StuckLauncher(FakeLauncher):
        def kill_worker(self, worker_user):
            self.kill_calls.append(worker_user)
            return False  # cannot stop the worker uid

    poster = FakePoster()
    box = RecordingInbox()
    dispatcher, *_ = make_dispatcher(tmp_path, st=st,
                                     launcher=StuckLauncher(alive="alive"),
                                     poster=poster, inbox=box)
    assert dispatcher.run_once() is False  # nothing launched, slot held
    dispatcher.run_once()  # still stuck: no second notice
    assert poster.posts == []
    assert len(box.records) == 1
    assert "остановку процессов" in box.records[0][2][0]
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("queued", "worker-stuck")


# --- class 4, r3 review #832: unknown DM delivery backs off an hour -------


def test_class4_r3_failing_inbox_waits_an_hour_before_retrying(tmp_path):
    """Given class 4 (r3 P2-c, retargeted 17.12.2026): the inbox record
    submission fails, When the dispatcher ticks again 15 s later, Then no
    second submit happens within the hour — the attempt time is persisted
    in the store, so a restart keeps the backoff; an hour later one retry
    is allowed."""
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    poster = FakePoster()
    box = RecordingInbox(fail_times=10**6)  # every submit fails
    clock = {"now": 1000.0}
    dispatcher, *_ = make_dispatcher(tmp_path, st=st, preflight=FailPreflight(),
                                     poster=poster, inbox=box, now=lambda: clock["now"])
    dispatcher.run_once()                 # the attempt at t=1000: failed
    assert box.attempts == 1
    clock["now"] += 15.0                  # the next 15 s poll tick
    dispatcher.run_once()
    assert box.attempts == 1              # no re-submit inside the hour
    # a RESTART 30 s in: a fresh dispatcher on the same store must keep the
    # persisted attempt time, not re-submit on its first tick
    clock["now"] += 15.0
    restarted, *_ = make_dispatcher(tmp_path, st=st, preflight=FailPreflight(),
                                     poster=poster, inbox=box, now=lambda: clock["now"])
    restarted.run_once()
    assert box.attempts == 1
    clock["now"] += 3570.0                # the hour is over
    dispatcher.run_once()
    assert box.attempts == 2              # exactly one retry, the hour starts again


def test_class4_r3_failing_worker_stuck_inbox_waits_an_hour(tmp_path, monkeypatch):
    """Given class 4 (r3 P2-c): the worker-stuck inbox submission fails,
    When the dispatcher keeps ticking, Then the audit record fires once per
    episode and the submit is re-attempted no sooner than an hour later —
    not on every 15 s tick."""
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True

    class StuckLauncher(FakeLauncher):
        def kill_worker(self, worker_user):
            self.kill_calls.append(worker_user)
            return False  # cannot stop the worker uid

    poster = FakePoster()
    box = RecordingInbox(fail_times=10**6)
    spy = AuditSpy()
    clock = {"now": 1000.0}
    dispatcher, *_ = make_dispatcher(
        tmp_path, st=st, launcher=StuckLauncher(alive="alive"),
        poster=poster, audit=spy, inbox=box, now=lambda: clock["now"])
    dispatcher.run_once()                 # the stuck episode begins, submit fails
    clock["now"] += 15.0
    dispatcher.run_once()
    assert box.attempts == 1              # no re-submit inside the hour
    clock["now"] += 3600.0
    dispatcher.run_once()
    assert box.attempts == 2              # the hourly retry
    assert [k for k, _ in spy.records].count("work-worker-stuck") == 1  # audit once per episode


# --- class 5: claiming work it does not do ------------------------------------




def test_class5_bus_stub_does_not_promise_work_the_queue_will_not_run(tmp_path):
    """Given class 5 (claiming work it does not do): a bus-routed watch item
    with stage 3 off — the shipped default, work runs paused — When the
    router posts its one staff line, Then the line does not promise a fix
    or an answer and says plainly the case was handed off for work."""
    st, w, _r, slack, *_a, _c, _calls, box, _o = make_route(tmp_path, triage_out=verdict("bus"))
    ts, _ = say(w, "сайт не работает, нужно поправить")
    run(w)
    item = st.route_item(WORK, ts)
    assert item["route"] == "bus" and item["status"] == "waiting_bus"
    (post,) = slack.posts
    assert post[2].startswith("Передал в работу.")
    assert "Ответ напишу" not in post[2]
    assert "исправл" not in post[2].casefold()




def test_class5_route_stub_template_is_the_quiet_one():
    """Given class 5: the stub bus text constant, When inspected, Then it
    never contains the false-promise phrases of the old template."""
    assert route_mod.STAFF_TEXT["bus"].startswith("Передал в работу.")
    assert "Илья" not in route_mod.STAFF_TEXT["bus"]
    assert "исправление" not in route_mod.STAFF_TEXT["bus"]


# --- class 6, r4 review #832: narrating its own silence -----------------------


def _claude_envelope(inner: dict | str, *, is_error: bool = False) -> str:
    if isinstance(inner, dict):
        inner = json.dumps(inner, ensure_ascii=False)
    return json.dumps({"is_error": is_error, "result": inner}, ensure_ascii=False)


def test_class6_r4_real_answer_still_posts(tmp_path):
    """Given class 6: the local turn found real facts, When the router
    advances the item, Then the answer still posts to the staff thread —
    the quiet verdict silences ONLY the nothing-to-send outcome."""
    st, w, _r, slack, *_ = make_route(
        tmp_path, triage_out=verdict("local"),
        local_out=json.dumps({"answer": "Заказ синтетический отправлен вчера.", "escalate": ""}))
    ts, _ = say(w, "Где заказ клиента? не могу найти")
    run(w)
    assert st.route_item(WORK, ts)["status"] == "resolved"
    assert len(slack.posts) == 1
    assert "Заказ синтетический отправлен вчера." in slack.posts[0][2]
    assert "Если непонятно" in slack.posts[0][2]


def test_class6_r4_real_answer_wins_over_a_stray_nothing_flag(tmp_path):
    """Given class 6: the model set the nothing flag but also wrote a real
    answer, When the verdict is parsed, Then the answer wins — a stray flag
    never silences a real answer."""
    st, w, _r, slack, *_ = make_route(
        tmp_path, triage_out=verdict("local"),
        local_out=json.dumps({"answer": "Заказ синтетический отправлен вчера.",
                              "escalate": "", "nothing": True}))
    ts, _ = say(w, "Где заказ клиента? не могу найти")
    run(w)
    assert st.route_item(WORK, ts)["status"] == "resolved"
    assert len(slack.posts) == 1


def test_class6_r4_empty_answer_without_the_verdict_still_asks_owner(tmp_path):
    """Given class 6: the model returned neither an answer nor the explicit
    nothing verdict, When the verdict is parsed, Then the old safe default
    holds — the owner decides, nothing is invented and nothing silenced."""
    st, w, _r, slack, _a, _c, calls, box, _o = make_route(
        tmp_path, triage_out=verdict("local"),
        local_out=json.dumps({"answer": "", "escalate": "", "nothing": False}))
    ts, _ = say(w, "Как оформить это? помогите")
    run(w)
    item = st.route_item(WORK, ts)
    assert item["route"] == "owner" and item["status"] == "waiting_owner"
    assert len(box.records) == 1 and slack.dms == []


def test_r14_regression_is_error_nothing_json_escalates_like_main(tmp_path):
    """Given r14 REGRESSION route.py:266: rc=0 claude JSON has is_error and an
    inner nothing verdict, When the watch router advances the local route,
    Then the item escalates to the owner like main — error envelopes are not
    deliberate silence."""
    inner = json.dumps({"nothing": True, "answer": "", "escalate": ""}, ensure_ascii=False)
    wrapper = json.dumps({"is_error": True, "result": inner}, ensure_ascii=False)
    st, w, _r, slack, audit, _c, _calls, box, _out = make_route(
        tmp_path, triage_out=verdict("local"), local_out=wrapper)
    ts, _ = say(w, "Как оформить это? помогите")
    run(w)
    item = st.route_item(WORK, ts)
    assert item["route"] == "owner" and item["status"] == "waiting_owner"
    assert len(box.records) == 1 and slack.dms == []
    assert "route-local-nothing" not in audit.kinds()


def test_r15_regression_trailing_junk_after_nothing_json_escalates_like_main(tmp_path):
    """Given r15 REGRESSION route.py:266: rc=0 but the model output is
    `{"nothing":true} trailing`, When the watch router advances the local route,
    Then the item escalates to the owner like main — regex salvage is not
    deliberate silence."""
    st, w, _r, slack, audit, _c, _calls, box, _out = make_route(
        tmp_path, triage_out=verdict("local"), local_out='{"nothing":true} trailing')
    ts, _ = say(w, "Как оформить это? помогите")
    run(w)
    item = st.route_item(WORK, ts)
    assert item["route"] == "owner" and item["status"] == "waiting_owner"
    assert len(box.records) == 1 and slack.dms == []
    assert "route-local-nothing" not in audit.kinds()


def test_r15_regression_text_before_nothing_json_escalates_like_main(tmp_path):
    """Given r15 REGRESSION route.py:266: rc=0 with prose before the JSON object,
    When the watch router advances the local route, Then the item escalates to
    the owner like main."""
    inner = json.dumps({"nothing": True, "answer": "", "escalate": ""}, ensure_ascii=False)
    st, w, _r, slack, audit, _c, _calls, box, _out = make_route(
        tmp_path, triage_out=verdict("local"), local_out=f"вот ответ: {inner}")
    ts, _ = say(w, "Как оформить это? помогите")
    run(w)
    item = st.route_item(WORK, ts)
    assert item["route"] == "owner" and item["status"] == "waiting_owner"
    assert len(box.records) == 1 and slack.dms == []
    assert "route-local-nothing" not in audit.kinds()


def test_r16_regression_nan_in_nothing_json_escalates_like_main(tmp_path):
    """Given r16: rc=0 `{"nothing":true,"score":NaN}`, When the watch router
    advances the local route, Then owner escalation like main — not resolved."""
    st, w, _r, slack, audit, _c, _calls, box, _out = make_route(
        tmp_path, triage_out=verdict("local"),
        local_out='{"nothing":true,"score":NaN,"answer":"","escalate":""}')
    ts, _ = say(w, "Как оформить это? помогите")
    run(w)
    item = st.route_item(WORK, ts)
    assert item["route"] == "owner" and item["status"] == "waiting_owner"
    assert len(box.records) == 1 and slack.dms == []
    assert "route-local-nothing" not in audit.kinds()


def test_r16_hh_silent_with_nan_stdout_is_quiet_recovery(tmp_path):
    """Given r16: `{"result":"HH_SILENT","score":NaN}` at rc=0, When the turn
    ends, Then quiet exhaustion — never via=none silent done."""
    runner, st, poster, _claude, spy = make_turns(tmp_path)

    def claude_nan_silent(**kwargs):
        body = (
            '{"session_id":"' + kwargs["session_id"]
            + '","result":"HH_SILENT","is_error":false,"score":NaN}'
        )
        return 0, body

    runner.claude = claude_nan_silent
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == []
    assert st.failed_request_count("general") == 1
    done_none = [f for kind, f in spy.records if kind == "turn_done" and f.get("via") == "none"]
    assert not done_none


def test_r16_empty_stdin_hh_say_then_hh_silent_is_quiet_not_done(tmp_path):
    """Given r16: empty stdin hh-say counts an attempt, When the model ends with
    HH_SILENT at rc=0, Then quiet recovery — not silent turn_done."""
    runner, st, poster, _claude, spy = make_turns(tmp_path)
    _start_sayd_for_runner(tmp_path, runner, st)
    turn_ids = []

    def claude_empty_then_silent(**kwargs):
        turn_ids.append(kwargs["env"]["HH_TURN_ID"])
        rc = hh_say.run(["--slot", "1"], stdin="", env=kwargs["env"])
        assert rc == 3
        return 0, json.dumps({
            "session_id": kwargs["session_id"],
            "result": SILENT_TOKEN,
            "is_error": False,
        })

    runner.claude = claude_empty_then_silent
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert st.turn_info(turn_ids[0])["say_attempts"] == 1
    assert poster.posts == []
    assert st.failed_request_count("general") == 1
    assert not any(kind == "turn_done" for kind, _ in spy.records)


# --- class 7, r10 #832: inverted silence contract ----------------------------

SILENT_NARRATION = "В тред ничего не отправил: заказ проверен, вопросов нет."
SILENT_TOKEN = turns_mod.SILENT_TOKEN


def test_class7_r10a_busy_listener_then_narration_is_quiet_exhausted(tmp_path):
    """Given (a): hh-say cannot connect (busy socket, no say_attempt), When
    the model ends rc=0 with narration, Then one quiet retry runs, the second
    pass still delivers nothing, failed_requests records the question, the
    owner gets one DM, and the staff thread stays empty."""
    runner, st, poster, _claude, spy = make_turns(tmp_path)
    sock_path = tmp_path / "runtime" / "hh-say.sock"
    poster_sayd = DmPoster()
    sayd.start(sock_path, st, poster_sayd, "O", lambda profile: {"username": "H_H"})
    runner.socket_path = str(sock_path)
    held = []
    for _ in range(sayd.MAX_CONNECTIONS):
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.connect(str(sock_path))
        held.append(conn)

    def claude_busy_then_narrate(**kwargs):
        rc = hh_say.run(["--slot", "1"], stdin="ответ", env=kwargs["env"])
        assert rc != 0
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": SILENT_NARRATION})

    try:
        runner.claude = claude_busy_then_narrate
        st.enqueue("general", turn_event(1))
        runner.run_pending("general")
    finally:
        for conn in held:
            conn.close()
    assert poster.posts == []
    assert st.queue_length("general") == 0
    assert st.failed_request_count("general") == 1
    assert not any(kind == "turn_done" for kind, _ in spy.records)
    assert poster.dms == []


def test_quiet_exhausted_inbox_submit_error_is_best_effort(tmp_path):
    """Given quiet exhaustion after rows settle, When the inbox submit raises,
    Then run_pending finishes, failed_requests holds the question, and the audit
    records unanswered-record-failed — the runner never propagates the error."""
    runner, st, poster, _claude, spy = make_turns(
        tmp_path, claude=TurnClaude(stdout=SILENT_NARRATION),
        inbox=RecordingInbox(fail_times=10**6))
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert st.queue_length("general") == 0
    assert st.failed_request_count("general") == 1
    assert poster.posts == []
    assert any(kind == "unanswered-record-failed" for kind, _ in spy.records)
    assert any(kind == "turn-quiet-exhausted" for kind, _ in spy.records)


def test_class7_r10b_deny_hook_shape_then_narration_matches_quiet_path(tmp_path):
    """Given (b): PreToolUse would deny hh-say with '<' in the text, When the
    model never delivers and ends rc=0 with narration, Then the quiet retry
    path matches (a): failed_requests and one owner DM, zero staff posts."""
    from tools.hh import deny_hook

    command = 'hh-say --slot 1 "Стоимость < 500 рублей"'
    assert deny_hook.decide("Bash", {"command": command}, "report") == "deny"
    runner, st, poster, _claude, spy = make_turns(
        tmp_path, claude=TurnClaude(stdout=SILENT_NARRATION))
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == []
    assert st.failed_request_count("general") == 1


def test_class7_r10c_explicit_hh_silent_token_settles_via_none(tmp_path):
    """Given (c): rc=0, no hh-say, final result exactly HH_SILENT, When the
    turn finishes, Then turn_done via=none, no retry, zero posts."""
    runner, st, poster, _claude, spy = make_turns(
        tmp_path, claude=TurnClaude(stdout=SILENT_TOKEN))
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == [] and poster.dms == []
    done = [fields for kind, fields in spy.records if kind == "turn_done"]
    assert done and done[-1]["via"] == "none"
    assert st.queue_length("general") == 0


def test_class7_r10d_hh_silent_with_failed_say_is_not_chosen_silence(tmp_path):
    """Given (d): HH_SILENT token but hh-say failed in the same turn, When the
    turn ends, Then quiet exhaustion — never via=none and no staff notice."""
    runner, st, poster, _claude, spy = make_turns(tmp_path)

    def claude_silent_but_attempted(**kwargs):
        st.count_turn_attempt(kwargs["env"]["HH_TURN_ID"])
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": SILENT_TOKEN})

    runner.claude = claude_silent_but_attempted
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == []
    assert st.failed_request_count("general") == 1
    assert not any(kind == "turn_done" for kind, _ in spy.records)


def test_class7_r5_failed_turn_still_gets_its_failure_notice(tmp_path):
    """Given class 7: the model turn itself failed (rc=1), When the turn
    finishes, Then the fixed failure notice still reaches the thread and the
    request is retried — silence never swallows the failure path."""
    runner, st, poster, _claude, spy = make_turns(
        tmp_path, claude=TurnClaude(rc=1, stdout=""))
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    texts = [text for _channel, _thread, text in poster.posts]
    assert any("Не получилось" in text for text in texts)
    assert any(kind == "turn_failed" for kind, _ in spy.records)
    assert st.queue_length("general") == 0  # the notice answered the request


def test_class7_r5_hh_say_turn_keeps_one_answer_and_no_runner_post(tmp_path):
    """Given class 7: the model DID answer through hh-say (the listener
    counted the post), When the turn finishes, Then the runner posts
    nothing on top of it — one answer per turn — and the audit carries
    turn_done via=hh-say."""
    runner, st, poster, _claude, spy = make_turns(tmp_path)

    def claude_with_hh_say(**kwargs):
        st.count_turn_post(kwargs["env"]["HH_TURN_ID"])
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": "готово"})

    runner.claude = claude_with_hh_say
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == [] and poster.updates == []
    done = [fields for kind, fields in spy.records if kind == "turn_done"]
    assert done and done[-1]["via"] == "hh-say"
    assert st.queue_length("general") == 0


def test_class7_r6_rejected_hh_say_is_quiet_recovery_not_failure_notice(tmp_path):
    """Given r13 P1-3: hh-say attempt, nothing delivered, rc=0, When the turn
    finishes, Then quiet exhaustion — no staff failure notice and no via=none."""
    runner, st, poster, _claude, spy = make_turns(tmp_path)

    def claude_rejected_say(**kwargs):
        st.count_turn_attempt(kwargs["env"]["HH_TURN_ID"])
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": SILENT_NARRATION})

    runner.claude = claude_rejected_say
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == []
    assert st.failed_request_count("general") == 1
    unresolved = [fields for kind, fields in spy.records if kind == "turn_unresolved"]
    assert unresolved and unresolved[-1].get("say_undelivered") is True
    assert not any(kind == "turn_failed" for kind, _ in spy.records)


def test_class7_r6_rejected_hh_say_exhausts_quiet_without_staff_post(tmp_path):
    """Given r13 P1-3: rejected hh-say at rc=0, When quiet retry is spent,
    Then failed_requests records the question and the staff thread stays empty."""
    runner, st, poster, _claude, _spy = make_turns(tmp_path)

    def claude_rejected_say(**kwargs):
        st.count_turn_attempt(kwargs["env"]["HH_TURN_ID"])
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": SILENT_NARRATION})

    runner.claude = claude_rejected_say
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == []
    assert st.queue_length("general") == 0
    assert st.failed_request_count("general") == 1


def _start_sayd_for_runner(tmp_path, runner, st):
    sock_path = tmp_path / "runtime" / "hh-say.sock"
    poster_sayd = DmPoster()
    sayd.start(sock_path, st, poster_sayd, "O", lambda profile: {"username": "H_H"})
    runner.socket_path = str(sock_path)
    return sock_path


def test_class7_r10e_delivered_hh_say_unchanged(tmp_path):
    """Given (e): hh-say delivered a post, When the turn ends, Then
    turn_done via=hh-say and no quiet retry."""
    runner, st, poster, _claude, spy = make_turns(tmp_path)

    def claude_with_hh_say(**kwargs):
        st.count_turn_post(kwargs["env"]["HH_TURN_ID"])
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": "готово"})

    runner.claude = claude_with_hh_say
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == [] and poster.dms == []
    done = [fields for kind, fields in spy.records if kind == "turn_done"]
    assert done and done[-1]["via"] == "hh-say"


@pytest.mark.parametrize("result", ["HH_SILENT.", "HH_SILENT extra", "HH_SIL"])
def test_class7_r10f_malformed_silent_token_is_unresolved(tmp_path, result):
    """Given (f): rc=0 without delivery and a malformed final result, When
    the turn finishes, Then quiet exhaustion — not via=none."""
    runner, st, poster, _claude, spy = make_turns(tmp_path, claude=TurnClaude(stdout=result))
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == []
    assert st.failed_request_count("general") == 1


def test_class7_r10g_quiet_budget_survives_restart_and_retry_can_deliver(tmp_path):
    """Given (g): quiet retry spends persisted budget, When the second attempt
    delivers hh-say (even after a new runner on the same store), Then
    turn_done via=hh-say and no owner DM."""
    calls = {"n": 0}
    runner, st, poster, _claude, spy = make_turns(tmp_path)

    def claude_retry_delivers(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return 0, json.dumps({"session_id": kwargs["session_id"], "result": SILENT_NARRATION})
        st.count_turn_post(kwargs["env"]["HH_TURN_ID"])
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": "готово"})

    runner.claude = claude_retry_delivers
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert st.queue_length("general") == 0 and st.failed_request_count("general") == 0
    assert poster.dms == []
    assert st.try_begin_quiet_retry(["E1"]) is False  # budget survived in the store
    runner2, _st, poster2, _c2, spy2 = make_turns(tmp_path)
    runner2.store = st
    runner2.claude = claude_retry_delivers
    calls["n"] = 1
    st.enqueue("general", turn_event(2, ts="20.0", ack_ts="2.1"))
    runner2.run_pending("general")
    done = [fields for kind, fields in spy2.records if kind == "turn_done"]
    assert done and done[-1]["via"] == "hh-say"
    assert poster2.dms == []


def test_class7_r10h_every_unresolved_request_gets_its_own_inbox_record(tmp_path):
    """Given (h): two threads exhaust quiet retry within an hour, When both land in
    failed_requests, Then each has its own coordinator record with a link (never an owner DM)."""
    box = RecordingInbox()
    runner, st, poster, _claude, _spy = make_turns(
        tmp_path, claude=TurnClaude(stdout=SILENT_NARRATION), inbox=box)
    st.enqueue("general", turn_event(1, channel="C0AAAAAAA"))
    st.enqueue("general", turn_event(2, channel="C0AAAAAAA", ts="20.0", thread_ts="20.0", ack_ts="2.1"))
    runner.run_pending("general")
    assert st.failed_request_count("general") == 2
    assert [key for key, _title, _body in box.records] == ["turns:unanswered:E1", "turns:unanswered:E2"]
    assert box.records[1][2] == [turns_mod.UNANSWERED_QUIET, "Сообщений: 1.",
                                 "https://slack.com/archives/C0AAAAAAA/p200"]
    assert "вопрос" not in str(box.records)  # links only, no staff text
    assert poster.posts == [] and poster.dms == []


def test_quiet_exhausted_records_before_the_rows_settle(tmp_path):
    """A stop between the two steps repeats the turn; it must not lose the record."""
    box = RecordingInbox()
    runner, st, _poster, _claude, _spy = make_turns(
        tmp_path, claude=TurnClaude(stdout=SILENT_NARRATION), inbox=box)
    seen = []
    settle = st.settle_quiet_exhausted
    st.settle_quiet_exhausted = lambda *a, **kw: (seen.append(len(box.records)), settle(*a, **kw))[1]
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert seen == [1] and st.failed_request_count("general") == 1


def test_model_failure_reaches_the_coordinator_once(tmp_path):
    box = RecordingInbox()
    runner, st, poster, _claude, _spy = make_turns(tmp_path, claude=TurnClaude(rc=1, stdout="boom"), inbox=box)
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert [text for *_where, text in poster.posts] == [turns_mod.MODEL_DOWN_TEXT]
    assert [(key, body[0]) for key, _t, body in box.records] == [
        ("turns:unanswered:E1", turns_mod.UNANSWERED_MODEL)]


def test_rejected_failure_notice_is_recorded_when_attempts_run_out(tmp_path):
    box = RecordingInbox()
    runner, st, poster, _claude, _spy = make_turns(tmp_path, claude=TurnClaude(rc=1, stdout="boom"), inbox=box)
    poster.fail_posts = poster.fail_updates = True
    st.enqueue("general", turn_event(1))
    for _ in range(turns_mod.MAX_FAILED_ATTEMPTS):
        assert box.records == []
        with pytest.raises(turns_mod.AnswerNotDelivered):
            runner.run_pending("general")
    assert st.failed_request_count("general") == 1
    assert [body[0] for _k, _t, body in box.records] == [turns_mod.UNANSWERED_FAILED]


def test_a_stop_at_the_last_failed_attempt_keeps_the_record(tmp_path):
    """The request leaves the queue for good, so its record must already be there."""
    box = RecordingInbox()
    runner, st, poster, _claude, _spy = make_turns(tmp_path, claude=TurnClaude(rc=1, stdout="boom"), inbox=box)
    poster.fail_posts = poster.fail_updates = True
    st.enqueue("general", turn_event(1))
    with pytest.raises(turns_mod.AnswerNotDelivered):
        runner.run_pending("general")
    settle = st.settle_turn

    def stop_after_commit(*args, **kwargs):
        settle(*args, **kwargs)
        raise SystemExit("stopped")

    st.settle_turn = stop_after_commit
    with pytest.raises(SystemExit):
        runner.run_pending("general")
    assert st.failed_request_count("general") == 1
    assert [key for key, _t, _b in box.records] == ["turns:unanswered:E1"]


def test_a_stored_promise_is_not_served_as_an_answer(tmp_path):
    """The bot stopped after the promise got into the answer cache: the restart asks the model again."""
    box = RecordingInbox()
    runner, st, _poster, claude, _spy = make_turns(
        tmp_path, claude=TurnClaude(say_text="Проверяю, ответ будет здесь."), hh_say=True, inbox=box)
    question = turn_event(1, ts="1.0")
    st.cache_put(question["user"], "C1", "1.0", question["text"], "Проверяю, ответ будет здесь.", now=1000.0)
    st.enqueue("general", question)
    runner.run_pending("general")
    assert len(claude.calls) == 1
    assert [body[0] for _k, _t, body in box.records] == [turns_mod.UNANSWERED_PROMISE]


def test_a_direct_chat_request_can_be_found_by_its_record(tmp_path):
    """Direct chats have no shared link: the record names the chat and the event."""
    box = RecordingInbox()
    runner, st, _poster, _claude, _spy = make_turns(tmp_path, claude=TurnClaude(rc=1, stdout="boom"), inbox=box)
    st.enqueue("general", turn_event(1, channel="D0DM00001"))
    runner.run_pending("general")
    assert box.records[0][2][-1] == "Личный чат D0DM00001, обращение E1"


@pytest.mark.parametrize("said, recorded", [
    ("Проверяю, ответ будет здесь.", True),
    ("<@U1> Проверяю, ответ будет здесь", True),
    ("Проверяю: ответ банка уже пришёл — платёж подтверждён.", False),
    ("Проверяю.\n\nЗаказ оплачен картой, чек пробит в 12:40, деньги дошли. Клиенту можно отдать пряжу. "
     "Это полный ответ.", False),
    ("Заказ оплачен, можно отдавать.", False),
])
def test_a_bare_promise_reaches_the_coordinator(tmp_path, said, recorded):
    """The turn's only post promises an answer that no one would send."""
    box = RecordingInbox()
    runner, st, _poster, _claude, _spy = make_turns(
        tmp_path, claude=TurnClaude(say_text=said), hh_say=True, inbox=box)
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert [body[0] for _k, _t, body in box.records] == ([turns_mod.UNANSWERED_PROMISE] if recorded else [])
    assert st.queue_length("general") == 0 and st.failed_request_count("general") == 0


@pytest.mark.parametrize("state, closed, recorded", [
    ("created", False, False), ("failed", False, True), ("uncertain", False, True), ("created", True, True)])
def test_a_promise_with_an_open_ticket_is_not_reported(tmp_path, state, closed, recorded):
    """An open ticket answers the thread by itself; a failed or a closed one does not."""
    box = RecordingInbox()
    runner, st, _poster, _claude, _spy = make_turns(
        tmp_path, claude=TurnClaude(say_text="Проверяю, ответ будет здесь."), hh_say=True, inbox=box)
    st.claim_ticket("C1", "1.0", "Vostos007/hollywool-ru", "site", now=1.0)
    st.ticket_creating("C1", "1.0", now=1.0)
    if state == "created":
        st.ticket_created("C1", "1.0", 7, now=1.0)
        st.sync_cases(now=1.0)
    elif state == "uncertain":
        st.ticket_uncertain("C1", "1.0", now=1.0)
    else:
        st.ticket_failed("C1", "1.0", "x", now=1.0)
    assert st.ticket_row("C1", "1.0")["state"] == state
    if closed:
        st.case_set("C1", "1.0", state="closed", closed_at=2.0)
        assert st.case("C1", "1.0")["state"] == "closed"
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert bool(box.records) is recorded


def test_r13_p2_4_fresh_request_in_batch_keeps_its_own_quiet_retry(tmp_path):
    """Given P2-4: E1 already spent its quiet retry, When E2 shares a turn
    with E1, Then try_begin_quiet_retry still spends budget for E2 alone."""
    _runner, st, _poster, _claude, _spy = make_turns(tmp_path)
    assert st.try_begin_quiet_retry(["E1"]) is True
    assert st.try_begin_quiet_retry(["E1"]) is False
    assert st.try_begin_quiet_retry(["E1", "E2"]) is True
    assert st.try_begin_quiet_retry(["E2"]) is False
    assert st.try_begin_quiet_retry(["E1", "E2"]) is False


def test_r13_rc0_is_error_is_quiet_not_failure_notice(tmp_path):
    """Given r13: rc=0 with is_error in JSON and no delivery, When the turn
    ends, Then quiet exhaustion with zero staff posts."""
    runner, st, poster, _claude, spy = make_turns(tmp_path)

    def claude_is_error(**kwargs):
        return 0, json.dumps({
            "session_id": kwargs["session_id"], "is_error": True, "result": "x",
        })

    runner.claude = claude_is_error
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == []
    assert st.failed_request_count("general") == 1
    assert not any(kind == "turn_failed" for kind, _ in spy.records)


def test_class7_r10_empty_stdin_hh_say_turn_is_quiet_not_failure_notice(tmp_path):
    """Given empty stdin: the listener counts the attempt then refuses, When the
    model ends rc=0 with narration, Then quiet exhaustion — no failure notice."""
    runner, st, poster, _claude, spy = make_turns(tmp_path)
    _start_sayd_for_runner(tmp_path, runner, st)

    def claude_empty_say(**kwargs):
        rc = hh_say.run(["--slot", "1"], stdin="", env=kwargs["env"])
        assert rc == 3
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": SILENT_NARRATION})

    runner.claude = claude_empty_say
    st.enqueue("general", turn_event(1))
    runner.run_pending("general")
    assert poster.posts == []
    assert st.failed_request_count("general") == 1




def test_class7_r5_destination_instruction_teaches_the_silence_contract():
    """Given class 7: DESTINATION_INSTRUCTION names hh-say and HH_SILENT."""
    text = re.sub(r"\s+", " ", turns_mod.DESTINATION_INSTRUCTION)
    assert "Ответить — значит вызвать hh-say" in text
    assert "HH_SILENT" in text


# --- class 4, r4 review #832: the cleanup-outage DM backs off an hour --------


def test_class4_r4_uncertain_cleanup_outage_dm_waits_an_hour(tmp_path):
    """Given class 4 (r4 #832): the cleanup-outage owner DM timed out after
    Slack actually received it, When the dispatcher keeps ticking every
    15 s and even restarts, Then no second DM leaves within the hour — the
    attempt time persists in the store (watch_meta), exactly like the
    isolation and worker-stuck notices; an hour later one retry is allowed."""

    class Leftovers(FakeBundleGit):
        def handoff_entries(self):
            return {1: 1}

        def cleanup_item_handoff(self, item_id, *, worker_identity):
            return 1  # the file stays: the outage continues

    poster = FakePoster()
    box = RecordingInbox(fail_times=10**6)
    clock = {"now": 1000.0}
    dispatcher, st, _ = make_dispatcher(tmp_path, git=Leftovers(), poster=poster,
                                        inbox=box, now=lambda: clock["now"])
    dispatcher.run_once()                 # the attempt at t=1000: failed
    assert box.attempts == 1
    clock["now"] += 15.0                  # the next 15 s poll tick
    dispatcher.run_once()
    assert box.attempts == 1              # no re-submit inside the hour
    # a RESTART 30 s in: a fresh dispatcher on the same store keeps the
    # persisted attempt time, not a new attempt on its first tick
    clock["now"] += 15.0
    restarted, _st, _ = make_dispatcher(tmp_path, st=st, git=Leftovers(), poster=poster,
                                        inbox=box, now=lambda: clock["now"])
    restarted.run_once()
    assert box.attempts == 1
    clock["now"] += 3570.0                # the hour is over
    dispatcher.run_once()
    assert box.attempts == 2              # exactly one retry, the hour starts again
