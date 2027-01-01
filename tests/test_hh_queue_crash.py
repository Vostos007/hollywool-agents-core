"""Queue crash matrix (task CI-01-01): a staff appeal survives a stop at any step.

The real path: listener.receive → process_one, store.py on a real SQLite file,
turns.py. Slack, the model and GitHub are in-memory fakes borrowed from the
sibling suites (test_hh_listener.FakePoster, test_hh_turns.FakeClaude); the
audit and the coordinator inbox are the real ones on tmp files (gh=None).
What Slack already accepted survives the "crash" (a BaseException, so no
`except Exception` handler eats it).

1. A run without crashes counts every kind of external step.
2. For every step N: a clean start, a crash BEFORE and right AFTER it, then a
   new Listener/TurnRunner on the same db file drained like a service
   restart (the processor's own pass + the catch-up pass), until nothing moves.
3. Every appeal is answered in Slack, or lies at the coordinator, or stays in
   the queue/inbox for a retry; nothing silently lost. A repeated identical
   answer is a separate counter, not an error (at-least-once).
4. Scenarios: one question; two messages in one thread; model crashed; model
   silent; Slack refused once.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import json
import logging
import sqlite3

import pytest

from tests.test_hh_listener import BOT, ROUTES as SHIPPED_ROUTES, FakePoster as _Poster
from tests.test_hh_turns import FakeClaude
from tools.hh import audit as audit_mod
from tools.hh import catchup as catchup_mod
from tools.hh import inbox as inbox_mod
from tools.hh import listener, store as store_mod, turns
from tools.hh.slack_ops import SlackError

CHANNEL = _HH_INTAKE
ROUTES = {**SHIPPED_ROUTES, "intake": {"channels": [CHANNEL]}}
NOW = 1_771_000_000.0
DAY = "2026-11-02"
STAFF = "USTAFF77"
LOG = logging.getLogger("hh.test")
# inside the catch-up's first window (now minus one hour), unlike "100.0"
T1, T2 = f"{NOW - 60:.6f}", f"{NOW - 59:.6f}"
QUESTIONS = ("пропали баллы", "не пришёл чек")

# scenario -> (messages as (ts, thread_ts), model behaviour, Slack refusals)
SCENARIOS = {
    "one_question": ([(T1, None)], "answer", 0),
    "two_in_thread": ([(T1, None), (T2, T1)], "answer", 0),
    "model_crashed": ([(T1, None)], "raise", 0),
    "model_rc_fail": ([(T1, None)], "rc_fail", 0),
    "model_silent": ([(T1, None)], "silent", 0),
    "model_unresolved": ([(T1, None)], "unresolved", 0),
    "slack_refused_once": ([(T1, None)], "answer", 1),
}
# model modes whose turn ends without an hh-say call; the value is the final text
NO_SAY = {"rc_fail": "модель упала", "silent": turns.SILENT_TOKEN, "unresolved": "Готово."}


@pytest.fixture(autouse=True)
def no_fsync(monkeypatch):
    """A dead process keeps what it committed; fsync only matters for a dead machine and takes most of the time."""
    connect = sqlite3.connect

    def fast(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.execute("PRAGMA synchronous=OFF")
        return db

    monkeypatch.setattr(sqlite3, "connect", fast)


class Crash(BaseException):
    """The process died here (SIGKILL-like: no `except Exception` compensates)."""


class Probe:
    """Counts the external steps of ONE listener life in the order they start
    (a model turn nests its hh-say steps); the armed one raises Crash before
    it starts or right after it returned."""

    def __init__(self):
        self.log: list[str] = []  # start order
        self.arm = None  # (step number, "before" | "after")
        self.dead = False  # after the crash nothing of this life reaches the db, Slack or a file

    def die(self, why):
        self.dead = True
        raise Crash(why)

    def step(self, name, run):
        if self.dead:  # a `finally` of the dead process
            raise Crash(f"{name} (already dead)")
        self.log.append(name)
        n, where = self.arm or (None, None)
        armed = n == len(self.log)
        if armed and where == "before":
            self.die(f"{name} (before)")
        try:
            out = run()
        except BaseException as exc:
            if armed and where == "after":
                self.die(f"{name} (after, it failed inside: {type(exc).__name__})")
            raise
        if armed and where == "after":
            self.die(f"{name} (after)")
        return out


class Probed:
    """Wrap an object: the listed methods become counted steps `label:name`."""

    def __init__(self, inner, probe, label, names):
        self._p = (inner, probe, label, frozenset(names))

    def __getattr__(self, name):
        inner, probe, label, names = self._p
        if probe.dead:
            raise Crash(f"{label}:{name} (already dead)")
        attr = getattr(inner, name)
        if name in names and callable(attr):
            return lambda *a, **k: probe.step(f"{label}:{name}", lambda: attr(*a, **k))
        return attr


DB_STEPS = (
    "inbox_put", "finish_inbox", "claim_and_finish_inbox", "enqueue_and_finish_inbox",
    "inbox_fail", "record_handoff_deliveries", "remember_thread", "set_ack_ts",
    "begin_turn", "end_turn", "open_turn", "close_turn", "count_turn_attempt",
    "count_turn_post", "record_say_text", "clear_turn_say_text", "settle_turn",
    "try_begin_quiet_retry", "settle_quiet_exhausted", "set_busy_until",
    "beat_and_clear_busy", "cache_put", "set_watch_meta", "set_catchup_watermark",
    "advance_reply_cursor", "clear_catchup_resume",
)
SLACK_STEPS = ("add_reaction", "post_thread", "update", "post", "history", "replies")


class Slack(_Poster):
    """The sibling FakePoster plus the history the catch-up reads. What Slack
    accepted (posts, reactions, history) lives in this one object shared by
    both lives, so it survives the crash."""

    def __init__(self, refusals=0):
        super().__init__()
        self.history_msgs: dict[str, list[dict]] = {}
        self.refusals_left = refusals
        self._stamp = NOW + 1000.0

    def wire(self, message: dict) -> None:
        self.history_msgs.setdefault(message["channel"], []).append(dict(message))

    def _window(self, msgs, oldest, latest):
        lo, hi = catchup_mod._micro(oldest), catchup_mod._micro(latest)
        return [m for m in msgs if lo is not None and hi is not None and lo < (catchup_mod._micro(m["ts"]) or lo) <= hi]

    def history(self, channel, oldest, latest, limit, cursor=None):
        # conversations.history has no thread replies: only replies() gives them
        roots = [m for m in self.history_msgs.get(channel, []) if m.get("thread_ts") in (None, m["ts"])]
        return sorted(self._window(roots, oldest, latest),
                      key=lambda m: catchup_mod._micro(m["ts"])), None

    def replies(self, channel, thread_ts, limit, cursor=None, oldest=None, latest=None):
        msgs = [dict(m, thread_ts=thread_ts) for m in self.history_msgs.get(channel, [])
                if m.get("ts") == thread_ts or m.get("thread_ts") == thread_ts]
        if oldest is not None:
            msgs = self._window(msgs, oldest, latest)
        start = int(cursor or 0)
        return msgs[start:start + limit], (str(start + limit) if start + limit < len(msgs) else None)

    def post_thread(self, channel, thread_ts, text, **style):
        if self.refusals_left:
            self.refusals_left -= 1
            raise SlackError()
        ts = f"{self._stamp:.6f}"
        self._stamp += 1.0
        self.history_msgs.setdefault(channel, []).append(
            {"user": BOT, "ts": ts, "thread_ts": thread_ts, "text": text})
        return super().post_thread(channel, thread_ts, text, **style)


class CoordinatorInbox:
    """The real coordinator inbox on a tmp file, no gh: the record stays in the file."""

    def __init__(self, state_dir):
        self._inner = inbox_mod.Inbox(state_dir=state_dir, gh=None, now=lambda: NOW)

    def submit(self, *args, **kwargs):
        return self._inner.submit(*args, drain_now=False, **kwargs)

    def records(self) -> list[dict]:
        path = self._inner.path
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] \
            if path.exists() else []


class Model(FakeClaude):
    """The sibling FakeClaude; an answer goes out the way hh-say sends it
    (attempt counted, Slack post, post counted, text kept)."""

    def __init__(self, slack, mode):
        super().__init__(stdout=NO_SAY.get(mode, "ответ модели"), rc=1 if mode == "rc_fail" else 0)
        self.slack, self.mode, self.store = slack, mode, None

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.mode == "raise":
            raise RuntimeError("model process died")
        if self.mode not in NO_SAY:
            turn_id = kwargs["env"]["HH_TURN_ID"]
            channel, thread_ts, _user = self.store.turn_info(turn_id)["targets"][0]
            # the answer names the questions the model was shown: verdict() looks for them in Slack
            shown = json.dumps(kwargs, ensure_ascii=False, default=str)
            answer = " ".join([self.stdout, *(q for q in QUESTIONS if q in shown)])
            self.store.count_turn_attempt(turn_id)
            try:  # hh-say catches the Slack refusal: an attempt, no post
                self.slack.post_thread(channel, thread_ts, answer)
            except SlackError:
                return super().__call__(**kwargs)
            self.store.count_turn_post(turn_id)
            self.store.record_say_text(turn_id, answer)
        return super().__call__(**kwargs)


class AuditSpy:
    """audit.Audit on a tmp file, as a counted step."""

    def __init__(self, state_dir, probe):
        self._inner = audit_mod.Audit(state_dir, today=lambda: DAY, stamp=lambda: "2026-11-02T12:00:00")
        self._probe, self.records = probe, []

    def record(self, kind, **fields):
        def write():
            self._inner.record(kind, **fields)
            self.records.append((kind, fields))  # only what really reached the file

        self._probe.step(f"audit:{kind}", write)


class World:
    """One service life. The Slack state, the audit, the coordinator inbox and
    the db FILE outlive it; Store, Listener and TurnRunner are rebuilt."""

    def __init__(self, root, slack, audit, coord, probe, mode):
        self.slack, self.coord, self.probe, self.db = slack, coord, probe, root / "state.db"
        self.store = st = Probed(store_mod.Store(self.db), probe, "db", DB_STEPS)
        poster = Probed(slack, probe, "slack", SLACK_STEPS)
        model = Model(poster, mode)  # hh-say sends through the same Slack
        model.store = st
        self.runner = turns.TurnRunner(
            store=st, audit=audit, poster=poster, state_dir=root,
            claude=lambda **kw: probe.step("model:claude", lambda: model(**kw)),
            replies=poster.replies, now=lambda: NOW, day=lambda: DAY, bot_user=BOT,
            socket_path=str(root / "hh-say.sock"),
            profile_style=lambda profile: {"username": "H_H"}, routes=ROUTES,
            inbox=Probed(coord, probe, "coord", ("submit",)),
        )
        self.eng = listener.Listener(
            routes=ROUTES, bot_user=BOT, owner_id=_HH_OWNER, store=st, audit=audit,
            poster=poster, turn_runner=self.runner.run_pending, day=lambda: DAY, now=lambda: NOW,
        )
        self.catch = catchup_mod.CatchUp(
            store=st, audit=audit, poster=poster, routes=ROUTES, handle=self.eng.receive,
            bot_user=BOT, now=lambda: NOW,
        )

    def service_pass(self) -> tuple:
        """What the service does by itself: the processor loop's pass (queued
        profiles first, then inbox rows) and the catch-up pass."""
        try:
            for profile in self.store.queued_profiles():
                self.runner.run_pending(profile)
        except Exception as exc:  # noqa: BLE001 - the loop logs the type and goes on
            LOG.info("turn runner: %s", type(exc).__name__)
        while True:
            done = self.eng.process_one()
            if done is None or done[1] == "retrying":
                break
        try:
            self.catch.run_pass()
        except Exception as exc:  # noqa: BLE001 - same as the catch-up timer thread
            LOG.info("catch-up: %s", type(exc).__name__)
        return self.snapshot()

    def snapshot(self) -> tuple:
        return tuple(sorted(self._rows())) + (len(self.slack.posts), len(self.coord.records()))

    def _rows(self) -> list:
        db = sqlite3.connect(self.db)
        try:
            return [("queue", p) for (p,) in db.execute("SELECT payload FROM queue")] + \
                   [("inbox", f"{c}:{t}", a) for c, t, a in db.execute("SELECT channel, ts, attempts FROM inbox")] + \
                   [("failed", e, r) for e, r in db.execute("SELECT event_id, reason FROM failed_requests")]
        finally:
            db.close()

    def drain(self) -> None:
        """Passes until a full round changes nothing (bounded)."""
        last = None
        for _round in range(6):
            now = self.service_pass()
            if now == last:
                return
            last = now


def appeal(ts, thread_ts=None, text=QUESTIONS[0]):
    event = {"type": "message", "channel": CHANNEL, "channel_type": "channel", "ts": ts,
             "user": STAFF, "text": text}
    if thread_ts:
        event["thread_ts"] = thread_ts
    return event


def live_key(event) -> str:
    return f"live:{event['channel']}:{event['ts']}"


def run(root, messages, mode, refusals=0, arm=None):
    """One life (an optional crash at step N), then a fresh life drained to a stop."""
    slack = Slack(refusals)
    for event in messages:  # Slack holds them all from the start
        slack.wire(event)
    audit = AuditSpy(root / "audit", None)
    coord = CoordinatorInbox(root / "coord")
    first = World(root, slack, audit, coord, Probe(), mode)
    audit._probe = first.probe
    first.probe.arm = arm
    crashed = False
    try:
        for event in messages:  # the envelopes arrive; the worker drains after each
            assert first.eng.receive(live_key(event), event) == "inboxed"
            while True:
                done = first.eng.process_one()
                if done is None or done[1] == "retrying":
                    break
        first.service_pass()
    except Crash:
        crashed = True
    steps = list(first.probe.log)
    assert crashed == (arm is not None), f"step {arm} of {steps}"
    second = World(root, slack, audit, coord, Probe(), mode)
    audit._probe = second.probe
    second.drain()
    return steps, verdict(messages, slack, second, audit, mode)


def verdict(messages, slack, world, audit, mode) -> dict:
    """Per appeal: answered / coordinator / retry / failed-visible / silent by rule / lost.
    Answered needs both: a turn's audit record with the event id, and a post that
    Slack accepted in the appeal's own thread: it names the question, or it is
    the fixed "the model is down" text of a failed turn."""
    out = dict.fromkeys(("answered", "coordinator", "retry", "failed_visible", "silent_rule", "lost", "dup"), 0)
    rows = world._rows()
    done = {kind: set() for kind in ("turn_done", "turn_failed", "turn-quiet-exhausted")}
    for kind, fields in audit.records:
        if kind in done and not (kind == "turn_done" and fields.get("via") == "none"):  # silence is no answer
            done[kind].update(fields.get("event_ids", []))
    failed = {e: reason for kind, e, reason in (r for r in rows if r[0] == "failed")}
    posts = len(slack.posts)  # every text the bot put in a thread (the ack is a reaction here)
    for event in messages:
        keys = {live_key(event), f"catchup:{CHANNEL}:{event['ts']}"}
        root = event.get("thread_ts") or event["ts"]
        texts = [p[2] for p in slack.posts if p[:2] == (event["channel"], root)]
        if (keys & (done["turn_done"] | done["turn_failed"]) and any(event["text"] in t for t in texts)
                or keys & done["turn_failed"] and turns.MODEL_DOWN_TEXT in texts):
            out["answered"] += 1
        elif any(kind == "queue" and json.loads(v)["event_id"] in keys
                 or kind == "inbox" and v == f"{CHANNEL}:{event['ts']}" for kind, v, *_ in rows):
            out["retry"] += 1
        elif world.coord.records() and (keys & done["turn-quiet-exhausted"]
                                        or any(failed.get(k) == turns.QUIET_FAILED_REASON for k in keys)):
            out["coordinator"] += 1  # the record is in the coordinator's file (gh may still be pending)
        elif any(failed.get(k) == turns.QUIET_FAILED_REASON for k in keys):
            out["lost"] += 1  # turns.py promises a coordinator record for quiet-unresolved: none came
        elif keys & set(failed):
            out["failed_visible"] += 1  # attempts exhausted: failed_requests, visible in `status`, by design
        elif mode == "silent" and any(kind == "turn_done" and f.get("via") == "none" and keys & set(f.get("event_ids", []))
                 for kind, f in audit.records):
            out["silent_rule"] += 1  # the model's chosen HH_SILENT: nothing is owed
        else:
            out["lost"] += 1
    out["dup"] = max(0, posts - out["answered"])  # at-least-once: a repeated answer is not an error
    return out


def appeals(name):
    msgs, mode, refusals = SCENARIOS[name]
    return [appeal(*m, text=q) for m, q in zip(msgs, QUESTIONS)], mode, refusals


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_run_without_crash_counts_every_external_step(tmp_path, name):
    messages, mode, refusals = appeals(name)
    steps, result = run(tmp_path, messages, mode, refusals)
    assert {"db", "slack", "audit", "model"} <= {s.split(":")[0] for s in steps}, steps
    assert result["lost"] == 0 and result["retry"] == 0, result
    if mode == "answer":  # a refused post is retried inside the turn
        assert result["answered"] == len(messages), result


# A loss found by the matrix and pinned below as strict xfail (issue #848):
# the quiet-unresolved rows are settled into failed_requests BEFORE the
# coordinator record is written, and nothing after a restart re-sends it.
QUIET_GAP = ("model_unresolved", {
    "after": {"db:settle_quiet_exhausted", "db:set_watch_meta"},
    "before": {"db:set_watch_meta", "coord:submit"},
})


def crash_points(tmp_path, name, where):
    messages, mode, refusals = appeals(name)
    clean, _ = run(tmp_path / f"{name}-clean", messages, mode, refusals)
    def at(n):  # the crash at step n of this scenario
        return lambda root: run(root, messages, mode, refusals, arm=(n, where))[1]

    for n, step in enumerate(clean, 1):
        yield step, at(n)


@pytest.mark.parametrize("where", ["before", "after"])
def test_crash_at_every_step_loses_nothing(tmp_path, where):
    lost, runs = {}, 0
    for name in sorted(SCENARIOS):
        known = QUIET_GAP[1][where] if name == QUIET_GAP[0] else set()
        for step, crash in crash_points(tmp_path, name, where):
            if step in known:
                continue
            runs += 1
            result = crash(tmp_path / f"{name}-{runs}")
            if result["lost"]:
                lost[(name, step, where)] = result
    assert runs > 150 and not lost, f"{runs} runs; lost: {lost}"


@pytest.mark.parametrize("where, step", sorted((w, s) for w, steps in QUIET_GAP[1].items() for s in steps))
@pytest.mark.xfail(strict=True, reason="quiet-unresolved: rows reach failed_requests before the coordinator "
                                      "record; a crash in between leaves the question with nobody but `status` (issue #848)")
def test_known_loss_quiet_unresolved_before_the_coordinator_record(tmp_path, where, step):
    name = QUIET_GAP[0]
    for got, crash in crash_points(tmp_path, name, where):
        if got == step:
            result = crash(tmp_path / "known")
            assert result["lost"] == 0, result  # the rule; issue #848 says why it fails here
