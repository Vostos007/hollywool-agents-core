"""Batches (26.11.2026): one author's messages in one thread or DM become one turn.

The listener and the turn runner are real, on a real sqlite store; Slack and
the model are fakes and the clock is a hand-moved number. The eyes ack stays
immediate, only the model turn waits for the batch window.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import json

import pytest

from tools.hh import listener, prefilter, roles, store as store_mod, turns

from tests.test_hh_listener import BOT, OWNER, ROUTES, AuditSpy, FakePoster

INTAKE = _HH_INTAKE
LIMITED = "U0LIMITED1"
WINDOW, MAX_WAIT = prefilter.batch_settings(ROUTES)
# DM batching is opt-in (review #68): these routes give DMs the shared window.
DM_BATCH = dict(ROUTES, batch=dict(ROUTES["batch"], dm_window_s=WINDOW))


class FakeClaude:
    """The model answers through hh-say (r9 #832): like the real socket
    path, the answer is posted into the turn's thread and counted for the
    open turn — the runner itself never posts a model answer."""

    def __init__(self):
        self.prompts = []
        self._store = None
        self._poster = None

    def bind(self, store, poster):
        """Late-bind the hh-say side; a restarted rig rebinds to its own
        store and poster (the same state.db, a fresh connection)."""
        self._store = store
        self._poster = poster

    def __call__(self, **kwargs):
        self.prompts.append(kwargs["prompt"])
        turn_id = kwargs["env"]["HH_TURN_ID"]
        channel, thread, _author = self._store.turn_info(turn_id)["targets"][0]
        self._poster.post_thread(channel, thread, "ответ модели")
        self._store.count_turn_post(turn_id)
        # r6 #832: the listener also remembers the text the post carried.
        self._store.record_say_text(turn_id, "ответ модели")
        return 0, json.dumps({"session_id": kwargs["session_id"], "result": "ответ модели"})


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class Rig:
    """One listener life: store, runner and listener on the given db path."""

    def __init__(self, tmp_path, clock, *, routes=ROUTES, poster=None, claude=None):
        self.store = store_mod.Store(tmp_path / "state.db")
        self.poster = poster or FakePoster()
        self.claude = claude or FakeClaude()
        if isinstance(self.claude, FakeClaude):
            self.claude.bind(self.store, self.poster)
        self.audit = AuditSpy()
        window, max_wait = prefilter.batch_settings(routes)
        self.runner = turns.TurnRunner(
            store=self.store, audit=self.audit, poster=self.poster, state_dir=tmp_path,
            claude=self.claude, replies=self.poster.replies, now=clock, day=lambda: "2026-11-26",
            bot_user=BOT, socket_path=str(tmp_path / "hh-say.sock"),
            batch_window_s=window, batch_max_wait_s=max_wait,
        )
        self.eng = listener.Listener(
            routes=routes, bot_user=BOT, owner_id=OWNER, store=self.store, audit=self.audit,
            poster=self.poster, turn_runner=self.runner.run_pending, day=lambda: "2026-11-26",
            now=clock,
        )

    def send(self, key, event):
        """The live path: inbox, then the worker's processing of the row."""
        assert self.eng.receive(key, event) == "inboxed"
        while self.eng.process_one() is not None:
            pass

    def poll(self):
        """One worker-loop pass over the queued profiles (as _processor_loop does)."""
        for profile in self.store.queued_profiles():
            self.runner.run_pending(profile)

    def close(self):
        self.store._db.close()


def thread_reply(text, ts, *, user=LIMITED, thread_ts="999000.0"):
    return {"type": "message", "channel": INTAKE, "ts": ts, "thread_ts": thread_ts,
            "user": user, "text": text}


def dm(text, ts, *, user=LIMITED):
    return {"type": "message", "channel_type": "im", "channel": "D0DM00001", "ts": ts,
            "user": user, "text": text}


def served(rig, thread_ts="999000.0"):
    rig.store.remember_thread(INTAKE, thread_ts, "loyalty-intake", trigger_ts=thread_ts)


def ts_of(clock):
    return f"{clock.now:.6f}"


def order(prompt, *texts):
    positions = [prompt.find(text) for text in texts]
    assert all(pos >= 0 for pos in positions), positions
    return positions == sorted(positions)


def test_shipped_window_and_cap():
    assert (WINDOW, MAX_WAIT) == (150.0, 300.0)
    assert prefilter.kind_windows(ROUTES) == (0.0, 0.0)  # DMs and mentions at once


def mention(text, ts, *, user=LIMITED, channel="C0WORK0001"):
    return {"type": "app_mention", "channel": channel, "ts": ts, "user": user,
            "text": f"<@{BOT}> {text}"}


def test_dm_and_mention_run_at_once_by_default(tmp_path):
    # Given the shipped config (window_s = 150, dm/mention windows 0)
    clock = Clock()
    rig = Rig(tmp_path, clock)
    rig.send("D1", dm("dm один", ts_of(clock)))
    clock.now += 1
    rig.send("D2", dm("dm два", ts_of(clock)))
    rig.poll()
    # Then every DM is its own turn right away, as before batching.
    assert len(rig.claude.prompts) == 2
    clock.now += 1
    rig.send("M1", mention("посмотри заказ", ts_of(clock)))
    rig.poll()
    assert len(rig.claude.prompts) == 3


def test_dm_window_setting_delays_dms_only(tmp_path):
    clock = Clock()
    routes = dict(ROUTES, batch=dict(ROUTES["batch"], dm_window_s=30))
    rig = Rig(tmp_path, clock, routes=routes)
    rig.send("D1", dm("dm один", ts_of(clock)))
    rig.poll()
    assert rig.claude.prompts == []
    clock.now += 31
    rig.poll()
    assert len(rig.claude.prompts) == 1


@pytest.mark.parametrize("bad", [-1, "10", True, 10**9])
def test_broken_kind_window_means_at_once(bad):
    routes = dict(ROUTES, batch=dict(ROUTES["batch"], dm_window_s=bad, mention_window_s=bad))
    assert prefilter.kind_windows(routes) == (0.0, 0.0)


def test_batch_answer_is_not_cached_single_answer_is(tmp_path):
    # Given two thread messages batched into one turn
    clock = Clock()
    rig = Rig(tmp_path, clock)
    served(rig)
    rig.send("E1", thread_reply("сколько баллов", ts_of(clock)))
    clock.now += 10
    rig.send("E2", thread_reply("и когда сгорят", ts_of(clock)))
    clock.now += WINDOW + 1
    rig.poll()
    assert len(rig.claude.prompts) == 1
    # Then neither phrase carries the batch answer in the cache.
    assert rig.store.cache_get(LIMITED, INTAKE, "999000.0", "сколько баллов", now=clock.now) is None
    assert rig.store.cache_get(LIMITED, INTAKE, "999000.0", "и когда сгорят", now=clock.now) is None
    # A single DM turn is not cached: DM answers must not replay in channels (r7 #832).
    dm_ts = ts_of(clock)
    rig.send("D1", dm("один вопрос", dm_ts))
    rig.poll()
    assert rig.store.cache_get(LIMITED, "D0DM00001", dm_ts, "один вопрос", now=clock.now) is None


def test_three_thread_messages_in_two_minutes_are_one_turn(tmp_path):
    # Given three replies of one author in a served thread, one minute apart
    clock = Clock()
    rig = Rig(tmp_path, clock)
    served(rig)
    for index, text in enumerate(["первое сообщение", "второе сообщение", "третье сообщение"]):
        rig.send(f"E{index}", thread_reply(text, ts_of(clock)))
        rig.poll()
        # Then the eyes ack is immediate and no model turn ran yet.
        assert len(rig.poster.reactions) == index + 1
        assert rig.claude.prompts == []
        clock.now += 60
    # When the window after the last message closes
    clock.now += WINDOW - 60 + 1
    rig.poll()
    # Then exactly one turn ran with all three texts in order, and the queue is empty.
    assert len(rig.claude.prompts) == 1
    assert order(rig.claude.prompts[0], "первое сообщение", "второе сообщение", "третье сообщение")
    assert rig.store.queue_length("loyalty-intake") == 0
    rig.poll()
    assert len(rig.claude.prompts) == 1


def test_three_dm_messages_are_one_turn_answered_in_the_first_thread(tmp_path):
    clock = Clock()
    rig = Rig(tmp_path, clock, routes=DM_BATCH)
    first_ts = ts_of(clock)
    for index, text in enumerate(["dm один", "dm два", "dm три"]):
        rig.send(f"D{index}", dm(text, ts_of(clock)))
        rig.poll()
        clock.now += 40
    assert rig.claude.prompts == []
    clock.now += WINDOW
    rig.poll()
    assert len(rig.claude.prompts) == 1
    assert order(rig.claude.prompts[0], "dm один", "dm два", "dm три")
    # One answer, in the thread of the first DM of the batch.
    answers = [post for post in rig.poster.posts if post[2] == "ответ модели"]
    assert [(post[0], post[1]) for post in answers] == [("D0DM00001", first_ts)]


def test_a_message_after_the_window_is_its_own_turn(tmp_path):
    clock = Clock()
    rig = Rig(tmp_path, clock)
    served(rig)
    rig.send("E1", thread_reply("до окна", ts_of(clock)))
    clock.now += WINDOW + 1
    rig.poll()
    assert len(rig.claude.prompts) == 1
    clock.now += 30
    rig.send("E2", thread_reply("после окна", ts_of(clock)))
    rig.poll()
    assert len(rig.claude.prompts) == 1  # the second one waits for its own window
    clock.now += WINDOW + 1
    rig.poll()
    assert len(rig.claude.prompts) == 2
    assert "после окна" in rig.claude.prompts[1] and "до окна" not in rig.claude.prompts[1]


def test_the_cap_runs_the_batch_even_while_messages_keep_coming(tmp_path):
    # Given a message every 140 s (each inside the window of the previous one)
    clock = Clock()
    rig = Rig(tmp_path, clock)
    served(rig)
    start = clock.now
    for index in range(3):
        rig.send(f"E{index}", thread_reply(f"кусок {index}", ts_of(clock)))
        rig.poll()
        assert rig.claude.prompts == []
        clock.now += 140
    # When max_wait_s since the first message passes (window from the last has not)
    clock.now = start + MAX_WAIT
    rig.poll()
    # Then the batch runs as one turn.
    assert len(rig.claude.prompts) == 1
    assert order(rig.claude.prompts[0], "кусок 0", "кусок 1", "кусок 2")


def test_restart_mid_window_neither_loses_nor_duplicates(tmp_path):
    # Given two messages queued, then the listener stops mid-window
    clock = Clock()
    rig = Rig(tmp_path, clock)
    served(rig)
    rig.send("E1", thread_reply("до рестарта один", ts_of(clock)))
    clock.now += 30
    second = thread_reply("до рестарта два", ts_of(clock))
    rig.send("E2", second)
    rig.close()
    # When a new listener life starts on the same state.db and a third message arrives
    clock.now += 30
    claude = FakeClaude()
    rig2 = Rig(tmp_path, clock, claude=claude)
    rig2.poll()  # the startup drain: the batch is still inside its window
    assert claude.prompts == []
    rig2.send("E3", thread_reply("после рестарта", ts_of(clock)))
    # And a catch-up copy plus a redelivered envelope of an already queued message
    assert rig2.eng.handle_envelope(f"catchup:{INTAKE}:{second['ts']}", dict(second)) == "duplicate"
    assert rig2.eng.receive("E2", dict(second)) in ("duplicate", "inboxed")
    while rig2.eng.process_one() is not None:
        pass
    clock.now += WINDOW + 1
    rig2.poll()
    # Then one turn carries every message exactly once.
    assert len(claude.prompts) == 1
    prompt = claude.prompts[0]
    assert order(prompt, "до рестарта один", "до рестарта два", "после рестарта")
    assert prompt.count("до рестарта два") == 1
    assert rig2.store.queue_length("loyalty-intake") == 0


@pytest.mark.parametrize("batch", [{"window_s": 0, "max_wait_s": 300}, None,
                                   {"window_s": "150", "max_wait_s": 300},
                                   {"window_s": -1, "max_wait_s": 300}])
def test_batching_off_or_broken_is_the_old_behavior(tmp_path, batch):
    routes = {key: value for key, value in ROUTES.items() if key != "batch"}
    if batch is not None:
        routes["batch"] = batch
    assert prefilter.batch_settings(routes)[0] == 0.0
    clock = Clock()
    rig = Rig(tmp_path, clock, routes=routes)
    served(rig)
    for index in range(3):
        rig.send(f"E{index}", thread_reply(f"сразу {index}", ts_of(clock)))
        clock.now += 10
    # Every message ran its own turn right away, as before.
    assert len(rig.claude.prompts) == 3


def test_owner_confirmation_is_not_held_and_takes_the_batch_along(tmp_path):
    # Given the owner's held message, then the owner's «да» in the same thread
    clock = Clock()
    rig = Rig(tmp_path, clock)
    served(rig)
    rig.send("E1", thread_reply("посмотри баллы", ts_of(clock), user=OWNER))
    assert rig.claude.prompts == []
    clock.now += 5
    rig.send("E2", thread_reply("да", ts_of(clock), user=OWNER))
    # Then the turn runs at once, with both messages.
    assert len(rig.claude.prompts) == 1
    assert order(rig.claude.prompts[0], "посмотри баллы", '"да"')


def test_answer_to_a_cardinal_request_is_not_held(tmp_path):
    # Given a thread where the bot posted the cardinal-action notice
    clock = Clock()
    rig = Rig(tmp_path, clock)
    served(rig)
    rig.poster.thread_messages[(INTAKE, "999000.0")] = [
        {"ts": "999000.0", "user": LIMITED, "text": "начислите баллы"},
        {"ts": "999000.5", "user": BOT, "text": f"<@{_HH_APPROVER}> <@{OWNER}>, {roles.ACTION_NOTICE_MARK}."},
    ]
    # When the owner answers in that thread / Then the turn runs at once.
    rig.send("E1", thread_reply("начисли 100 баллов", ts_of(clock), user=OWNER))
    assert len(rig.claude.prompts) == 1


def test_a_staff_reply_in_a_cardinal_thread_still_batches(tmp_path):
    clock = Clock()
    rig = Rig(tmp_path, clock)
    served(rig)
    rig.poster.thread_messages[(INTAKE, "999000.0")] = [
        {"ts": "999000.5", "user": BOT, "text": f"<@{_HH_APPROVER}> <@{OWNER}>, {roles.ACTION_NOTICE_MARK}."},
    ]
    rig.send("E1", thread_reply("ещё деталь", ts_of(clock)))
    assert rig.claude.prompts == []


def test_different_authors_in_one_thread_are_separate_batches(tmp_path):
    clock = Clock()
    rig = Rig(tmp_path, clock)
    served(rig)
    rig.send("E1", thread_reply("от первого", ts_of(clock)))
    clock.now += 10
    rig.send("E2", thread_reply("от второго", ts_of(clock), user="U0LIMITED2"))
    clock.now += WINDOW + 1
    rig.poll()
    assert len(rig.claude.prompts) == 2


def test_legacy_rows_without_batch_fields_run_at_once(tmp_path):
    # Given a row queued by the previous release (no hold / queued_at)
    clock = Clock()
    rig = Rig(tmp_path, clock)
    rig.store.enqueue("general", {
        "event_id": "OLD", "channel": "D0DM00001", "thread_ts": "5.0", "user": LIMITED,
        "ts": "5.0", "text": "старый запрос", "profile": "general", "authority": "report",
        "ack_ts": None,
    })
    rig.poll()
    assert len(rig.claude.prompts) == 1


def test_owner_thumbs_with_skin_tone_is_not_held(tmp_path):
    clock = Clock()
    rig = Rig(tmp_path, clock)
    served(rig)
    rig.send("E1", thread_reply("👍🏻", ts_of(clock), user=OWNER))
    assert len(rig.claude.prompts) == 1


def test_later_dm_messages_of_a_batch_carry_no_duplicate_thread_history(tmp_path):
    # Given a DM batch whose first thread already holds a long bot answer
    clock = Clock()
    rig = Rig(tmp_path, clock, routes=DM_BATCH)
    first = ts_of(clock)
    rig.poster.thread_messages[("D0DM00001", first)] = [
        {"ts": first, "user": LIMITED, "text": "dm один"},
        {"ts": f"{clock.now + 1:.6f}", "user": BOT, "text": "ИСТОРИЯ-ТРЕДА"},
    ]
    rig.send("D1", dm("dm один", first))
    clock.now += 30
    rig.send("D2", dm("dm два", ts_of(clock)))
    clock.now += WINDOW + 1
    rig.poll()
    assert len(rig.claude.prompts) == 1
    assert rig.claude.prompts[0].count("ИСТОРИЯ-ТРЕДА") <= 1
