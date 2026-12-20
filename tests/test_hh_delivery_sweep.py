"""Crash-injection sweep of the delivery contract (r7-C, r8).

A scripted live scenario runs through the real Socket Mode entry with a
frozen clock: an intake top-level message, a DM, a follow-up in the thread
the bot just served, a service command and a model failure, plus a
pre-served old thread whose replies hold one message BEFORE the bot's
trigger and one after it. The r8 scenarios add: the plain and app_mention
copies of ONE mentioned message filed together before the worker runs, a
late LIVE plain reply older than the served thread's trigger, and a plain
follow-up in a fresh thread whose participation lookup is ratelimited in
the live phase.

Every store commit, poster call and model run of the live phase AND of the
restart is an injection point, enumerated automatically: the store's sqlite
connection, the poster and the model callable are wrapped, and a recording
run numbers the points. Each injection run then fails exactly ONE point — a
process-stopping BaseException everywhere, and additionally a SlackError at
the Slack boundary — cuts the scenario at that moment (messages after a
crash never arrived), "restarts" with fresh Listener/Runner/CatchUp over
the same state.db file, redelivers the envelopes Slack would retry (they
were never acked), runs the catch-up and the turn runner to quiescence; an
injection that fires INSIDE that young restart kills it in turn and one
final clean life settles everything. Then the written contract is checked
for every request:

- answered (model answer, cached answer or the fixed failure notice),
  still queued, or recorded in failed_requests (visible in `status`);
- no request answered more than twice (at-least-once with one bounded
  retry);
- the replies older than the old thread's trigger — the catch-up copy and
  the late live delivery alike — never become requests.

The number of exercised injection points is printed.
"""
from __future__ import annotations
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.hh import catchup as catchup_mod
from tools.hh import listener as listener_mod
from tools.hh import store as store_mod
from tools.hh import turns as turns_mod
from tools.hh.routing import load_routes
from tools.hh.slack_ops import ACK_TEXT, SlackError

ROUTES = load_routes(Path(__file__).resolve().parents[1] / "tools/hh/routes.toml")
BOT = "UBOT"
OWNER = _HH_OWNER
INTAKE = _HH_INTAKE  # the routed intake channel of the shipped routes.toml
DM = "DMAREA"
OTHER = "COTHER"
STAFF = "USTAFF77"
STAFF2 = "USTAFF88"
OLD_USER = "USTAFF55"

NOW = 1_800_000_000.0  # frozen clock: the scenario is fully deterministic
DAY = "2027-01-15"


def ts(micros: int) -> str:
    """A Slack ts `micros` after NOW (exact microseconds, zero-padded)."""
    total = round(NOW * 1_000_000) + micros
    return f"{total // 1_000_000}.{total % 1_000_000:06d}"


M1, M2, M3, M4, M5 = ts(10_000), ts(20_000), ts(40_000), ts(50_000), ts(60_000)
M6, M8 = ts(70_000), ts(85_000)
# The pre-served old thread: root, a reply BEFORE the bot's trigger, the
# trigger itself, the bot's own reply and a fresh reply AFTER the trigger.
OLD_ROOT = ts(-120_000_000)
OLD_BEFORE = ts(-70_000_000)
OLD_LATE = ts(-55_000_000)   # the late LIVE delivery: older than the trigger
OLD_TRIG = ts(-50_000_000)
OLD_BOT = ts(-45_000_000)
OLD_NEW = ts(-30_000_000)
OLD_KEY = f"catchup:{INTAKE}:{OLD_BEFORE}"
# The fresh thread of the ratelimited lookup (r8): the bot answered in it
# (Slack proves it once the lookup is allowed to run), but the live
# participation check is ratelimited.
TROOT = ts(80_000)
TBOT = ts(82_000)


def _msg(channel, ts_, user, text, **over):
    event = {"type": "message", "channel": channel, "channel_type": "channel",
             "ts": ts_, "user": user, "text": text}
    event.update(over)
    return event


EV1 = _msg(INTAKE, M1, STAFF, "жалоба: баллы не отображаются MARKER-INTAKE")
EV2 = _msg(DM, M2, STAFF, "вопрос в личку MARKER-DM", channel_type="im")
EV3 = _msg(INTAKE, M3, STAFF, "дополнение по жалобе MARKER-FOLLOWUP", thread_ts=M1)
EV4 = {"type": "app_mention", "channel": OTHER, "ts": M4, "user": STAFF,
       "text": f"<@{BOT}> статус"}
EV5 = _msg(INTAKE, M5, STAFF2, "срочно посмотреть отчёт MARKER-BROKEN")
# r8: the plain and app_mention copies of ONE mentioned message (same
# channel+ts), filed together before the worker drains them.
EV6P = _msg(OTHER, M6, STAFF, f"<@{BOT}> глянь MARKER-MENTION")
EV6 = {"type": "app_mention", "channel": OTHER, "ts": M6, "user": STAFF,
       "text": f"<@{BOT}> глянь MARKER-MENTION"}
# r8: a late LIVE delivery of a plain reply older than the served thread's
# trigger — never a request.
EV7 = _msg(INTAKE, OLD_LATE, OLD_USER, "опоздавший ответ MARKER-LATE-LIVE",
           thread_ts=OLD_ROOT)
# r8: a plain follow-up in a fresh thread whose participation lookup is
# ratelimited in the live phase — the row must survive for the restart.
EV8 = _msg(INTAKE, M8, STAFF, "вопрос в свежем треде MARKER-FRESH-THREAD",
           thread_ts=TROOT)

# The request each scenario message becomes: event key -> (channel, thread,
# the marker its answer carries). EV5's answer is the fixed failure notice.
REQUESTS = {
    "EV1": (INTAKE, M1, "MARKER-INTAKE"),
    "EV2": (DM, M2, "MARKER-DM"),
    "EV3": (INTAKE, M1, "MARKER-FOLLOWUP"),
    "EV5": (INTAKE, M5, "MARKER-BROKEN"),
    "EV6": (OTHER, M6, "MARKER-MENTION"),
    "EV8": (INTAKE, TROOT, "MARKER-FRESH-THREAD"),
    f"catchup:{INTAKE}:{OLD_NEW}": (INTAKE, OLD_ROOT, "MARKER-OLDNEW"),
}
MARKERS = [marker for _channel, _thread, marker in REQUESTS.values()]
FAIL_MARKER = "MARKER-BROKEN"


class Crash(BaseException):
    """A process stop: deliberately NOT an Exception, so it escapes every
    `except Exception` handler exactly like a real kill would."""


class AuditSpy:
    def __init__(self):
        self.records = []

    def record(self, kind, **fields):
        self.records.append((kind, fields))


class FakeSocketClient:
    def __init__(self):
        self.acked = set()

    def send_socket_mode_response(self, response):
        self.acked.add(response["envelope_id"])


@dataclasses.dataclass
class SweepPoster:
    """Scripted Slack: fixed history/replies pages, a log of every post."""

    posts: list = dataclasses.field(default_factory=list)
    updates: list = dataclasses.field(default_factory=list)
    reactions: list = dataclasses.field(default_factory=list)
    posted_where: dict = dataclasses.field(default_factory=dict)  # ts -> (channel, thread)
    history_data: dict = dataclasses.field(default_factory=dict)
    replies_data: dict = dataclasses.field(default_factory=dict)
    fail_replies_for: set = dataclasses.field(default_factory=set)  # ratelimited (r8)
    _stamp: int = 0

    def post_thread(self, channel, thread_ts, text, **style):
        self._stamp += 1
        out_ts = ts(1_000_000 + self._stamp)  # just past "now", newer than any scripted ts
        self.posts.append((channel, thread_ts, text))
        self.posted_where[out_ts] = (channel, thread_ts)
        return out_ts

    def update(self, channel, ts_, text):
        self.updates.append((channel, ts_, text))

    def add_reaction(self, channel, ts_, name):
        self.reactions.append((channel, ts_, name))

    def replies(self, channel, thread_ts, limit, cursor=None, oldest=None, latest=None):
        if (channel, thread_ts) in self.fail_replies_for:
            raise SlackError(code="ratelimited")
        messages = self.replies_data.get((channel, thread_ts), [])
        if oldest is not None or latest is not None:
            messages = [m for m in messages
                        if (oldest is None or m["ts"] > oldest)
                        and (latest is None or m["ts"] <= latest)]
        # Paged on purpose (r8 review): a walk that always fits one page
        # never exercises the cursor advance across pages - the very logic
        # the settlement rule guards. One record per page forces every
        # served-thread walk (the old thread holds two in-window records)
        # across a page boundary.
        start = int(cursor or 0)
        page = messages[start:start + 1]
        nxt = start + 1
        return page, (str(nxt) if nxt < len(messages) else None)

    def history(self, channel, oldest, latest, limit, cursor=None):
        messages = [m for m in self.history_data.get(channel, []) if oldest < m["ts"] <= latest]
        return messages[:limit], None


class SweepClaude:
    """Scripted model: answers carry the served requests' markers; the
    broken request fails (rc=1, no output), which must surface as the fixed
    failure notice."""

    def __init__(self):
        self.prompts = []

    def __call__(self, **kwargs):
        prompt = kwargs["prompt"]
        self.prompts.append(prompt)
        found = [marker for marker in MARKERS if marker in prompt]
        if FAIL_MARKER in found:
            return 1, "", ""
        answer = "ответ: " + (" ".join(found) if found else "готово")
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": answer}), ""


class CommitProbe:
    """Wraps the store's sqlite connection: every commit() is an injection point."""

    def __init__(self, db, harness):
        self._db = db
        self._harness = harness

    def commit(self):
        self._harness._point("store:commit")
        return self._db.commit()

    def __getattr__(self, name):
        return getattr(self._db, name)


class PointPoster:
    """Every Slack call of the live phase is an injection point."""

    def __init__(self, inner, harness):
        self._inner = inner
        self._harness = harness

    def __getattr__(self, name):
        value = getattr(self._inner, name)
        if not callable(value):
            return value

        def call(*args, **kwargs):
            self._harness._point("poster:" + name)
            return value(*args, **kwargs)

        return call


class PointModel:
    def __init__(self, inner, harness):
        self._inner = inner
        self._harness = harness

    def __call__(self, **kwargs):
        self._harness._point("model:run")
        return self._inner(**kwargs)


def _old_thread_records():
    return {
        (INTAKE, OLD_ROOT): [
            {"type": "message", "ts": OLD_BEFORE, "user": OLD_USER, "thread_ts": OLD_ROOT,
             "text": "старое сообщение до триггера MARKER-OLDREPLY"},
            {"type": "message", "ts": OLD_LATE, "user": OLD_USER, "thread_ts": OLD_ROOT,
             "text": "опоздавший ответ MARKER-LATE-LIVE"},
            {"type": "message", "ts": OLD_TRIG, "user": OLD_USER, "thread_ts": OLD_ROOT,
             "text": "жалоба, из-за которой бот вошёл в тред"},
            {"type": "message", "ts": OLD_BOT, "user": BOT, "thread_ts": OLD_ROOT,
             "text": "ответ бота в старом треде"},
            {"type": "message", "ts": OLD_NEW, "user": OLD_USER, "thread_ts": OLD_ROOT,
             "text": "новое сообщение после триггера MARKER-OLDNEW"},
        ],
        (OTHER, M4): [dict(EV4, thread_ts=M4)],
        (INTAKE, TROOT): [
            {"type": "message", "ts": TROOT, "user": STAFF, "thread_ts": TROOT,
             "text": "корень свежего треда"},
            {"type": "message", "ts": TBOT, "user": BOT, "thread_ts": TROOT,
             "text": "ответ бота в свежем треде"},
        ],
    }


class Harness:
    """One listener life (and its restart) over one state.db."""

    def __init__(self, root: Path, *, fail_at: int | None = None, fail_mode: str = "crash"):
        self.root = root
        self.fail_at = fail_at
        self.fail_mode = fail_mode
        self.points: list[str] = []
        self.quiet = False
        self.audit = AuditSpy()
        self.raw_poster = SweepPoster(
            history_data={INTAKE: [dict(EV1), dict(EV5)]},
            replies_data=_old_thread_records(),
        )
        self.raw_claude = SweepClaude()
        self.final_store = None
        self.unacked: list[SimpleNamespace] = []
        self.arrived: list[str] = []  # envelopes this listener life saw at all

    def _point(self, label: str) -> None:
        if self.quiet:
            return
        index = len(self.points) + 1
        self.points.append(label)
        if self.fail_at == index:
            raise Crash() if self.fail_mode == "crash" else SlackError(code="ratelimited")

    # --- the live phase ----------------------------------------------------
    def _build_listener(self, store, poster, claude):
        runner = turns_mod.TurnRunner(
            store=store, audit=self.audit, poster=poster, state_dir=self.root,
            claude=self._hh_say_claude(store, poster, claude), replies=poster.replies,
            now=lambda: NOW, day=lambda: DAY, bot_user=BOT, socket_path="",
            profile_style=lambda profile: {"username": "H_H"},
        )
        eng = listener_mod.Listener(
            routes=ROUTES, bot_user=BOT, owner_id=OWNER, store=store, audit=self.audit,
            poster=poster, turn_runner=runner.run_pending,
            day=lambda: DAY, now=lambda: NOW,
        )
        return eng, runner

    @staticmethod
    def _hh_say_claude(store, poster, claude):
        """r9 #832: the model answers through hh-say. Like the real socket
        path, the answer is posted into the turn's thread and counted for
        the open turn — the runner itself never posts a model answer (a
        turn that ends without hh-say posts nothing). A Slack refusal is
        what the socket path returns as ok:false — the model sees it and
        retries the call once, like a live model does; a second refusal
        leaves the turn uncounted (the r9 silence contract)."""

        def saying(**kwargs):
            rc, stdout, stderr = claude(**kwargs)
            if rc == 0:
                turn_id = kwargs["env"]["HH_TURN_ID"]
                channel, thread, _author = store.turn_info(turn_id)["targets"][0]
                result = json.loads(stdout).get("result", "")
                try:
                    poster.post_thread(channel, thread, result)
                except SlackError:
                    poster.post_thread(channel, thread, result)  # the model's retry
                store.count_turn_post(turn_id)
            return rc, stdout, stderr

        return saying

    def run_live(self) -> None:
        store = store_mod.Store(self.root / "state.db")
        # A thread the bot served "before the process": its durable cursor is
        # the trigger ts (r7-B), so the reply before the trigger must never
        # become a request and the one after it must.
        store.remember_thread(INTAKE, OLD_ROOT, "loyalty-intake", now=NOW - 60.0, trigger_ts=OLD_TRIG)
        store._db = CommitProbe(store._db, self)
        poster = PointPoster(self.raw_poster, self)
        eng, _runner = self._build_listener(store, poster, PointModel(self.raw_claude, self))
        sock = FakeSocketClient()
        # One step may file several envelopes before the worker drains them:
        # the plain and app_mention copies of one message (r8) arrive as a
        # pair while the inbox still holds both.
        steps = [
            (None, [("EV1", EV1)]),
            (None, [("EV2", EV2)]),
            # The follow-up lands in Slack (the thread's replies) right
            # before its envelope is delivered, like a real message would.
            (lambda: self.raw_poster.replies_data.setdefault((INTAKE, M1), []).append(dict(EV3)),
             [("EV3", EV3)]),
            (None, [("EV4", EV4)]),
            (None, [("EV5", EV5)]),
            (None, [("EV6P", EV6P), ("EV6", EV6)]),
            (None, [("EV7", EV7)]),
            # The fresh thread's participation lookup is ratelimited for as
            # long as this listener life lasts (r8): the row must survive.
            (lambda: self.raw_poster.fail_replies_for.add((INTAKE, TROOT)),
             [("EV8", EV8)]),
        ]
        for slack_side, envelopes in steps:
            if slack_side is not None:
                slack_side()
            for key, event in envelopes:
                self.arrived.append(key)  # the envelope reached this listener life
                envelope = SimpleNamespace(type="events_api", envelope_id=key,
                                           payload={"event_id": key, "event": event})
                try:
                    listener_mod.on_envelope(eng, sock, envelope)
                except Crash:
                    self._close_life(store, sock, steps)  # nothing after this moment arrived
                    return
            try:
                _drain_inbox(eng)
            except Crash:
                self._close_life(store, sock, steps)
                return
        self._close_life(store, sock, steps)

    def _close_life(self, store, sock, steps) -> None:
        """End this listener life: model the redeliveries, kill the process."""
        self.quiet = True  # the restart lives manage their own recording
        self.unacked = [SimpleNamespace(type="events_api", envelope_id=key,
                                        payload={"event_id": key, "event": event})
                        for _pre, group in steps for key, event in group
                        if key not in sock.acked]
        # The process is gone: an open transaction rolls back (a real death
        # does the same) and the connection disappears with the process.
        store._db.rollback()
        store._db.close()

    # --- the restart -------------------------------------------------------
    def run_restart(self) -> None:
        # The ratelimited lookup was a condition of the dead life only.
        self.raw_poster.fail_replies_for.clear()
        try:
            self._one_restart()
        except Crash:
            # The young process died again mid-recovery: one final clean life
            # settles everything (its own catch-up and drain included).
            self.quiet = True
            self._one_restart()

    def _one_restart(self) -> None:
        self.quiet = False  # the restart records injection points like the live phase
        store = store_mod.Store(self.root / "state.db")
        store._db = CommitProbe(store._db, self)
        poster = PointPoster(self.raw_poster, self)
        eng, runner = self._build_listener(store, poster, PointModel(self.raw_claude, self))
        catch = catchup_mod.CatchUp(
            store=store, audit=self.audit, poster=poster, routes=ROUTES,
            handle=eng.receive, bot_user=BOT, now=lambda: NOW,
        )
        sock = FakeSocketClient()
        # Slack retries the envelopes it never saw acked (their INSERT into
        # the inbox is what failed or was cut off). The schedule is unknown
        # and nothing depends on it — the catch-up below covers the channels
        # — but the retry is part of the contract, so the sweep models it.
        try:
            for envelope in self.unacked:
                listener_mod.on_envelope(eng, sock, envelope)
            for _pass in range(6):  # run to quiescence, bounded
                try:
                    catch.run_pass()
                    _drain_inbox(eng)
                    for profile in store.queued_profiles():
                        runner.run_pending(profile)
                except (SlackError, turns_mod.AnswerNotDelivered):
                    continue  # transient at the Slack boundary: the next pass retries
            self.final_store = store
        except Crash:
            # The process died again: roll back, close, let the caller's
            # final clean life take over.
            store._db.rollback()
            store._db.close()
            raise


def _drain_inbox(eng) -> None:
    """The inbox worker loop's pass, by hand: tests never start the thread."""
    while True:
        done = eng.process_one()
        if done is None or done[1] == "retrying":
            return


def _count_answers(h: Harness, channel: str, thread: str, marker: str) -> int:
    """Deliveries that answered the request: its marker's posts and updates
    to its thread, plus the fixed failure notice for the broken request."""
    count = 0
    for post_channel, post_thread, text in h.raw_poster.posts:
        if (post_channel, post_thread) == (channel, thread) and marker in text and text != ACK_TEXT:
            count += 1
        if marker == FAIL_MARKER and (post_channel, post_thread) == (channel, thread) \
                and text == turns_mod.MODEL_DOWN_TEXT:
            count += 1
    for _channel, update_ts, text in h.raw_poster.updates:
        if h.raw_poster.posted_where.get(update_ts) == (channel, thread) \
                and marker in text and text != ACK_TEXT:
            count += 1
    return count


def _check_contract(h: Harness, label: str) -> None:
    store = h.final_store
    assert store is not None
    assert store.inbox_count() == 0, f"{label}: inbox left undrained"
    queued_ids = {json.loads(payload)["event_id"]
                  for (payload,) in store._db.execute("SELECT payload FROM queue")}
    failed_ids = {row[0] for row in store._db.execute("SELECT event_id FROM failed_requests")}
    assert queued_ids <= set(REQUESTS), f"{label}: unexpected queued rows: {queued_ids - set(REQUESTS)}"
    # Only messages that reached this listener life owe an answer: a crash
    # cuts the scenario, later envelopes simply never arrived. The old
    # thread's fresh reply is owed in every run: the restart always walks it.
    owed = {key for key in REQUESTS if key in set(h.arrived) or key.startswith("catchup:")}
    for key, (channel, thread, marker) in REQUESTS.items():
        if key not in owed:
            continue
        delivered = _count_answers(h, channel, thread, marker)
        assert delivered <= 2, f"{label}: {key} answered {delivered} times (at-least-once, one retry)"
        assert delivered >= 1 or key in queued_ids or key in failed_ids, \
            f"{label}: {key} is neither answered, queued nor in failed_requests"
    # The replies older than the old thread's trigger never became requests:
    # the catch-up copy (OLD_KEY) and the late LIVE delivery (EV7) alike —
    # no queue row, no failure record, no answer ever carries their markers.
    decided = {fields.get("event_id") for _kind, fields in h.audit.records}
    assert OLD_KEY not in decided, f"{label}: reply older than the trigger became a request"
    assert OLD_KEY not in queued_ids and OLD_KEY not in failed_ids, label
    assert "EV7" not in queued_ids and "EV7" not in failed_ids, \
        f"{label}: the late live reply older than the trigger became a request"
    assert _count_answers(h, INTAKE, OLD_ROOT, "MARKER-LATE-LIVE") == 0, label
    assert _count_answers(h, INTAKE, OLD_ROOT, "MARKER-OLDREPLY") == 0, label
    # Quiescence: with a healthy Slack and model the restart settles every
    # durable request — nothing may still sit in the queue (the invariant
    # allows "queued" for a live system between drains, not at rest here).
    assert not queued_ids, f"{label}: queue not drained: {queued_ids}"


def _run_one(root: Path, fail_at: int | None, fail_mode: str) -> Harness:
    harness = Harness(root, fail_at=fail_at, fail_mode=fail_mode)
    try:
        harness.run_live()
        harness.run_restart()
    except Exception as exc:  # noqa: BLE001 - surface the failing label, not a bare traceback
        pytest.fail(f"{fail_mode}@{fail_at}: {type(exc).__name__}: {exc}")
    return harness


def test_delivery_sweep(tmp_path):
    control = _run_one(tmp_path / "control", None, "crash")
    _check_contract(control, "control")
    points = control.points
    slack_points = [i for i, label in enumerate(points, 1) if label.startswith("poster:")]
    assert any(label.startswith("poster:replies") for label in points), "no thread walk exercised"
    print(f"[sweep] injection points exercised (live + restart): {len(points)} "
          f"({len(slack_points)} of them additionally take a SlackError)")
    assert len(points) >= 30, "the sweep degenerated: too few injection points"
    exercised = 0
    for index in range(1, len(points) + 1):
        harness = _run_one(tmp_path / f"crash{index:03d}", index, "crash")
        exercised += 1
        # The point was reached and fired (cleanup `finally` blocks may commit
        # once more before the Crash escapes — those are points too).
        assert len(harness.points) >= index
        _check_contract(harness, f"crash@{index}:{points[index - 1]}")
    for index in slack_points:
        harness = _run_one(tmp_path / f"slack{index:03d}", index, "slack")
        exercised += 1
        assert len(harness.points) >= index
        _check_contract(harness, f"slack@{index}:{points[index - 1]}")
    print(f"[sweep] runs: {1 + exercised} (1 control + {len(points)} crash + {len(slack_points)} SlackError)")
    assert exercised == len(points) + len(slack_points)
