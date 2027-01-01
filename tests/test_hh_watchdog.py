"""Offline heartbeat and coordinator-inbox notices with a fixed clock and a fake gh."""
import errno
import json
import os
import sqlite3
import stat
import sys
import threading
import time
from contextlib import closing

import pytest

from tools.hh import config, failure_notify, inbox as inbox_mod, roles, routing, watchdog, workrun
from tools.hh.listener import Listener
from tools.hh.store import Store

NOW = 1_700_000_000
OWNER = "U00000001"  # a well-formed foreign owner written into routes.toml
FIXED_REPO = inbox_mod.DEFAULT_REPO  # 17.12.2026: the one fixed sink (no DM anywhere)
STALE = "бот H_H не отвечает больше пяти минут."
UNKNOWN = "не удалось проверить, работает ли бот H_H."
RESTARTS = "бот H_H перезапускался 3 раз за последний час — похоже, он падает"


@pytest.fixture(autouse=True)
def fake_restarts(monkeypatch):
    def fake_run(_runner, argv, *, timeout, env):
        assert argv == ["systemctl", "--user", "show", "hh-listener.service", "-p", "NRestarts", "--value"]
        assert 0 < timeout <= 10
        assert config.BOT_TOKEN_VAR not in env
        return result

    result = {"exit": 0, "timeout": False, "stdout": b"0\n", "stderr": b""}
    monkeypatch.setattr(workrun.CommandRunner, "run", fake_run)
    return result


def test_given_legacy_db_when_processor_runs_then_watchdog_sees_its_beat(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE events (event_id TEXT PRIMARY KEY, seen_at TEXT)")
    store = Store(path, now=NOW)
    store.enqueue("general", {"text": "demo"})
    ran = threading.Event()
    listener = Listener(routes={}, bot_user="U00000002", owner_id=OWNER, store=store,
                        audit=None, poster=None, turn_runner=lambda _: ran.set(),
                        day=lambda: "2023-11-14", now=lambda: NOW)
    listener.start_processor()
    try:
        assert ran.wait(timeout=2)
    finally:
        listener.stop_processor()
    Store(path, now=NOW + 1)  # reapplying the migration preserves the beat
    sent = []
    watchdog.check(tmp_path, now=NOW + 300, notify=sent.append)
    assert sent == []
    watchdog.check(tmp_path, now=NOW + 301, notify=sent.append)
    assert sent == [STALE]


def test_heartbeat_denied_still_drains_queue(tmp_path, caplog):
    # Finding R2-1: a failed heartbeat write (here: an authorizer denying
    # INSERT into heartbeat) must be best effort - logged, throttled, never
    # a reason to skip the processor pass, or queued turns stop running.
    store = Store(tmp_path / "state.db", now=NOW)
    store.enqueue("general", {"text": "demo"})
    store._db.set_authorizer(
        lambda action, table, *_: sqlite3.SQLITE_DENY
        if (action, table) == (sqlite3.SQLITE_INSERT, "heartbeat") else sqlite3.SQLITE_OK
    )
    ran = threading.Event()
    listener = Listener(routes={}, bot_user="U00000002", owner_id=OWNER, store=store,
                        audit=None, poster=None, turn_runner=lambda _: ran.set(),
                        day=lambda: "2023-11-14", now=lambda: NOW)
    listener.start_processor()
    try:
        assert ran.wait(timeout=2)
    finally:
        listener.stop_processor()
    assert "heartbeat" in caplog.text


def test_busy_window_extends_the_deadline_but_is_clamped(tmp_path):
    # Round 3 B (replaces the round-2 boundary test that pinned an
    # UNCLAMPED busy_until): the window extends the deadline past the stale
    # threshold, but never past beat + turn timeout + grace (R2-4).
    store = Store(tmp_path / "state.db", now=NOW)
    store.record_heartbeat(now=NOW - 301)
    store.set_busy_until(now=NOW - 301, until=NOW + 900)
    cap = NOW - 301 + watchdog.TURN_BUSY_CAP_S
    sent = []
    watchdog.check(tmp_path, now=NOW, notify=sent.append)
    watchdog.check(tmp_path, now=cap, notify=sent.append)
    assert sent == []
    watchdog.check(tmp_path, now=cap + 1, notify=sent.append)
    assert sent == [STALE]
    watchdog.check(tmp_path, now=cap + 2, notify=sent.append)
    assert sent == [STALE]


def test_absurd_busy_until_is_clamped_at_read(tmp_path):
    # Codex repro (R2-4): busy_until = 1e15 is finite and must not hide a
    # hung listener forever; the cap is beat + turn timeout + grace.
    store = Store(tmp_path / "state.db", now=NOW)
    store.record_heartbeat(now=NOW)
    store.set_busy_until(now=NOW, until=1e15)
    cap = NOW + watchdog.TURN_BUSY_CAP_S
    sent = []
    watchdog.check(tmp_path, now=cap, notify=sent.append)
    assert sent == []
    watchdog.check(tmp_path, now=cap + 1, notify=sent.append)
    assert sent == [STALE]


def test_given_stale_beat_when_timer_reruns_then_only_a_new_outage_notifies(tmp_path):
    store = Store(tmp_path / "state.db", now=NOW)
    sent = []
    store.record_heartbeat(now=NOW - 301)
    watchdog.check(tmp_path, now=NOW, notify=sent.append)
    assert sent == [STALE]
    watchdog.check(tmp_path, now=NOW + 300, notify=sent.append)
    assert sent == [STALE]
    store.record_heartbeat(now=NOW + 600)
    watchdog.check(tmp_path, now=NOW + 600, notify=sent.append)
    assert sent == [STALE]
    watchdog.check(tmp_path, now=NOW + 901, notify=sent.append)
    assert sent == [STALE, STALE]


def test_locked_read_preserves_outage(tmp_path, monkeypatch):
    # Round 3 B: an unreadable tick (db locked) is unknown - it keeps the
    # previous health and never repeats nor drops the outage mark.
    path = tmp_path / "state.db"
    store = Store(path, now=NOW)
    store.record_heartbeat(now=NOW - 301)
    sent = []
    watchdog.check(tmp_path, now=NOW, notify=sent.append)

    connect = sqlite3.connect

    def no_wait(*args, **kwargs):
        return connect(*args, **(kwargs | {"timeout": 0}))

    monkeypatch.setattr(sqlite3, "connect", no_wait)
    with closing(connect(path)) as writer, writer:
        writer.execute("BEGIN EXCLUSIVE")
        watchdog.check(tmp_path, now=NOW + 300, notify=sent.append)
    watchdog.check(tmp_path, now=NOW + 600, notify=sent.append)
    assert sent == [STALE]


def test_one_blip_between_healthy_beats_does_not_notify(tmp_path):
    # Round 3 B: unknown keeps the previous health for up to 2 consecutive
    # ticks; the 3rd consecutive unknown is the outage (Codex repro: one
    # missing-db tick must not page, a missing row is not "never ran").
    path = tmp_path / "state.db"
    store = Store(path, now=NOW)
    sent = []
    store.record_heartbeat(now=NOW)
    watchdog.check(tmp_path, now=NOW, notify=sent.append)  # healthy
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM heartbeat")
    watchdog.check(tmp_path, now=NOW + 300, notify=sent.append)  # unknown 1
    store.record_heartbeat(now=NOW + 600)
    watchdog.check(tmp_path, now=NOW + 600, notify=sent.append)  # healthy reset
    assert sent == []
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM heartbeat")
    watchdog.check(tmp_path, now=NOW + 900, notify=sent.append)  # unknown 1
    watchdog.check(tmp_path, now=NOW + 1200, notify=sent.append)  # unknown 2
    assert sent == []
    watchdog.check(tmp_path, now=NOW + 1500, notify=sent.append)  # unknown 3 -> page
    watchdog.check(tmp_path, now=NOW + 1800, notify=sent.append)  # no repeat
    assert sent == [UNKNOWN]


def test_permanently_corrupt_db_pages_once(tmp_path):
    # Round 2 finding 2, round 3 B: a permanently corrupt db must not hide
    # a dead listener - exactly one plain DM after 3 consecutive unknown
    # ticks. The round-2 test pinned the silence; round 3 declared that
    # wrong, so it is replaced by this one.
    path = tmp_path / "state.db"
    path.write_bytes(b"not a database")
    sent = []
    watchdog.check(tmp_path, now=NOW, notify=sent.append)
    watchdog.check(tmp_path, now=NOW + 300, notify=sent.append)
    assert sent == []
    watchdog.check(tmp_path, now=NOW + 600, notify=sent.append)
    watchdog.check(tmp_path, now=NOW + 900, notify=sent.append)
    assert sent == [UNKNOWN]
    assert path.read_bytes() == b"not a database"


@pytest.mark.parametrize("problem", ["missing file", "missing table", "missing row"])
def test_given_no_readable_beat_when_timer_reruns_then_one_plain_notice(tmp_path, problem):
    path = tmp_path / "state.db"
    if problem == "missing table":
        path.touch()
    elif problem == "missing row":
        Store(path, now=NOW)
    before = path.read_bytes() if path.exists() else None
    sent = []
    watchdog.check(tmp_path, now=NOW, notify=sent.append)
    assert sent == []
    watchdog.check(tmp_path, now=NOW + 300, notify=sent.append)
    assert sent == []
    watchdog.check(tmp_path, now=NOW + 600, notify=sent.append)
    assert sent == [UNKNOWN]
    watchdog.check(tmp_path, now=NOW + 900, notify=sent.append)
    assert sent == [UNKNOWN]
    assert (path.read_bytes() if path.exists() else None) == before


def test_dedup_state_is_the_watchdogs_own_private_file(tmp_path):
    # Round 3 B: prev state lives in one small 0600 file of the watchdog's
    # own (atomic temp+rename), never in the listener db.
    path = tmp_path / "state.db"
    path.write_bytes(b"not a database")
    watchdog.check(tmp_path, now=NOW, notify=lambda _text: None)
    state_file = tmp_path / watchdog.STATE_NAME
    assert json.loads(state_file.read_text(encoding="utf-8")) == {
        "health": "healthy", "unknown_streak": 1, "notified": False,
    }
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(watchdog.STATE_NAME + ".tmp"))
    assert path.read_bytes() == b"not a database"  # the listener db is untouched


@pytest.mark.parametrize("stale_mode", [0o644, 0o666])
def test_saved_state_mode_is_0600_even_over_a_stale_tmp(tmp_path, stale_mode):
    # Round 4, review finding 4: the atomic save reused a fixed .tmp, so a
    # pre-existing temp file (a crashed run, loose umask) kept its old mode
    # through os.replace and the state file ended up 0644. mkstemp always
    # creates 0600; no leftover temp survives the save.
    path = tmp_path / "state.db"
    path.write_bytes(b"not a database")
    stale = tmp_path / (watchdog.STATE_NAME + ".tmp")
    stale.touch()
    stale.chmod(stale_mode)
    before_tmps = {p.name for p in tmp_path.glob(watchdog.STATE_NAME + "*.tmp")}
    old_umask = os.umask(0o022)
    try:
        watchdog.check(tmp_path, now=NOW, notify=lambda _text: None)
    finally:
        os.umask(old_umask)
    state_file = tmp_path / watchdog.STATE_NAME
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    # the save leaves no NEW temp behind; the foreign leftover is untouched
    assert {p.name for p in tmp_path.glob(watchdog.STATE_NAME + "*.tmp")} == before_tmps


def test_two_concurrent_ticks_page_once_and_never_collide(tmp_path):
    # Round 4, review finding 5 (barrier repro: concurrent DMs: 2, save
    # errors FileNotFoundError): two check() runs that start together used
    # to read the same mark and both DM. One exclusive flock covers the
    # whole read-assess-notify-save cycle; the loser exits without action.
    store = Store(tmp_path / "state.db", now=NOW)
    store.record_heartbeat(now=NOW - 301)
    barrier = threading.Barrier(2)
    sent, errors = [], []

    def slow_notify(text):
        sent.append(text)
        time.sleep(0.3)  # widen the window the second tick used to slip into

    def tick():
        try:
            barrier.wait(timeout=5)
            watchdog.check(tmp_path, now=NOW, notify=slow_notify)
        except BaseException as exc:  # noqa: BLE001 - recorded, then asserted
            errors.append(type(exc).__name__)

    threads = [threading.Thread(target=tick) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    assert not any(thread.is_alive() for thread in threads)
    assert sent == [STALE]  # exactly one DM for one outage
    saved = json.loads((tmp_path / watchdog.STATE_NAME).read_text(encoding="utf-8"))
    assert saved["notified"] is True


def test_lock_error_fails_the_run_while_busy_is_a_clean_exit(tmp_path, monkeypatch, fake_inbox, capsys):
    # Round 5, review finding 1 (repro: flock raises ENOLCK over a stale
    # beat, three main() runs exit 0 with 0 reads and 0 DMs): every OSError
    # from flock was read as "another run holds the lock", so the timer
    # reported success for a check that never ran. Only EWOULDBLOCK/EAGAIN
    # means busy; any other lock error must fail the unit visibly.
    monkeypatch.setenv("HOME", str(tmp_path))
    Store(tmp_path / ".local" / "state" / "hh" / "state.db", now=NOW).record_heartbeat(now=NOW - 301)
    monkeypatch.setattr(watchdog, "read_beat",
                        lambda _path: pytest.fail("the check must not run without the lock"))

    def enolock(_fd, _op):
        raise OSError(errno.ENOLCK, "no record locks available")

    monkeypatch.setattr(watchdog.fcntl, "flock", enolock)
    for _ in range(3):
        assert watchdog.main(clock=lambda: NOW) != 0
    assert fake_inbox[0] == []  # no check ran, so no record
    assert "ENOLCK" in capsys.readouterr().err  # the errno name, no secrets

    def busy(_fd, _op):
        raise BlockingIOError(errno.EWOULDBLOCK, "held by another tick")

    monkeypatch.setattr(watchdog.fcntl, "flock", busy)
    assert watchdog.main(clock=lambda: NOW) == 0
    assert fake_inbox[0] == []  # busy: another tick owns this cycle
    assert capsys.readouterr().err == ""


def test_given_send_fails_when_timer_reruns_then_attempt_is_not_marked_delivered(tmp_path):
    def reject(_):
        raise RuntimeError

    watchdog.check(tmp_path, now=NOW, notify=lambda _: pytest.fail("unknown tick 1 must not page"))
    watchdog.check(tmp_path, now=NOW + 300, notify=lambda _: pytest.fail("unknown tick 2 must not page"))
    with pytest.raises(RuntimeError):
        watchdog.check(tmp_path, now=NOW + 600, notify=reject)
    sent = []
    watchdog.check(tmp_path, now=NOW + 900, notify=sent.append)
    assert sent == [UNKNOWN]


# --- the one decision function, table-driven (round 3 B) ----------------------

def beat(beat_at=1000.0, busy_until=None):
    return watchdog.Beat(beat_at=beat_at, busy_until=busy_until)


HEALTHY, UNHEALTHY = watchdog.Health.HEALTHY, watchdog.Health.UNHEALTHY
STATE = watchdog.State
UNREADABLE = watchdog.Unreadable("locked")

CASES = [
    # (prev state, observation, now, want health, want page, want state)
    # ok: the stale threshold and its boundary
    (STATE(), beat(), 1300, HEALTHY, False, STATE()),
    (STATE(), beat(), 1301, UNHEALTHY, True, STATE(UNHEALTHY, 0, True)),
    (STATE(UNHEALTHY, 0, True), beat(), 1500, UNHEALTHY, False, STATE(UNHEALTHY, 0, True)),
    (STATE(UNHEALTHY, 0, True), beat(1500), 1501, HEALTHY, False, STATE()),
    (STATE(HEALTHY, 2, False), beat(), 1000, HEALTHY, False, STATE()),
    # ok: the busy window extends the deadline, clamped at the turn cap
    (STATE(), beat(1000, 1500), 1400, HEALTHY, False, STATE()),
    (STATE(), beat(1000, 1500), 1500, HEALTHY, False, STATE()),
    (STATE(), beat(1000, 1500), 1501, UNHEALTHY, True, STATE(UNHEALTHY, 0, True)),
    (STATE(), beat(1000, 1100), 1300, HEALTHY, False, STATE()),
    (STATE(), beat(1000, 1100), 1301, UNHEALTHY, True, STATE(UNHEALTHY, 0, True)),
    (STATE(), beat(1000, 1e15), 1960, HEALTHY, False, STATE()),
    (STATE(), beat(1000, 1e15), 1961, UNHEALTHY, True, STATE(UNHEALTHY, 0, True)),
    (STATE(), beat(1000, float("inf")), 1301, UNHEALTHY, True, STATE(UNHEALTHY, 0, True)),
    # unreadable: unknown keeps the previous health for 2 ticks, then unhealthy
    (STATE(), UNREADABLE, 99999, HEALTHY, False, STATE(HEALTHY, 1, False)),
    (STATE(HEALTHY, 1, False), UNREADABLE, 99999, HEALTHY, False, STATE(HEALTHY, 2, False)),
    (STATE(HEALTHY, 2, False), UNREADABLE, 99999, UNHEALTHY, True, STATE(UNHEALTHY, 3, True)),
    (STATE(UNHEALTHY, 3, True), UNREADABLE, 99999, UNHEALTHY, False, STATE(UNHEALTHY, 4, True)),
    (STATE(UNHEALTHY, 0, True), UNREADABLE, 99999, UNHEALTHY, False, STATE(UNHEALTHY, 1, True)),
    (STATE(HEALTHY, 2, False), beat(1301), 1301, HEALTHY, False, STATE()),
]


@pytest.mark.parametrize("prev,observation,now,want_health,want_page,want_state", CASES)
def test_assess_transitions(prev, observation, now, want_health, want_page, want_state):
    health, page, state = watchdog.assess(now, observation, prev)
    assert (health, page, state) == (want_health, want_page, want_state)


def test_read_beat_buckets_every_failure_as_unreadable(tmp_path):
    missing = tmp_path / "absent.db"
    assert watchdog.read_beat(missing) == watchdog.Unreadable("missing file")
    empty = tmp_path / "empty.db"
    empty.touch()
    assert watchdog.read_beat(empty) == watchdog.Unreadable("missing table")
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a database")
    assert watchdog.read_beat(corrupt) == watchdog.Unreadable("corrupt")
    stocked = tmp_path / "row.db"
    Store(stocked, now=NOW)
    assert watchdog.read_beat(stocked) == watchdog.Unreadable("missing row")
    live = Store(tmp_path / "live.db", now=NOW)
    live.record_heartbeat(now=NOW)
    live.set_busy_until(now=NOW, until=NOW + 960)
    assert watchdog.read_beat(tmp_path / "live.db") == watchdog.Beat(NOW, NOW + 960)


@pytest.fixture
def fake_inbox(tmp_path, monkeypatch):
    """The fixed coordinator sink with a fake gh: created issues land here,
    nothing touches Slack, and HOME points at the test tree."""
    monkeypatch.setenv("HOME", str(tmp_path))
    created = []
    fail = {"create": False}

    class FakeGh:
        def run(self, argv):
            if argv[0] == "api":
                return {"exit": 0, "timeout": False, "stdout": json.dumps(created).encode(), "stderr": b""}
            if argv[:2] == ["issue", "create"]:
                if fail["create"]:
                    return {"exit": 1, "timeout": False, "stdout": b"", "stderr": b"boom"}
                body = argv[argv.index("--body") + 1]
                created.append(body)
                return {"exit": 0, "timeout": False,
                        "stdout": f"https://github.com/x/y/issues/{len(created)}".encode(), "stderr": b""}
            raise AssertionError(argv)

    monkeypatch.setattr(failure_notify, "_gh", lambda: FakeGh())
    routes = tmp_path / "routes.toml"
    # routes.toml names a DIFFERENT well-formed owner: 17.12.2026 (and round
    # 3 A before it) say it must never steer the notice recipient.
    routes.write_text(f'[roles]\nextended = ["U00000003"]\nowner = "{OWNER}"\n')
    monkeypatch.setattr(routing, "ROUTES_FILE", routes)
    monkeypatch.setattr(config, "protect_listener", lambda: None)
    return created, fail


def test_given_failed_unit_when_notifier_runs_then_the_inbox_gets_only_unit_name(fake_inbox):
    created, _fail = fake_inbox
    assert failure_notify.main(["hh-listener.service"]) == 0
    assert len(created) == 1
    assert "бот H_H упал: hh-listener.service" in created[0]
    assert "hh-coordinator-key:" in created[0]  # the dedupe marker line


@pytest.mark.parametrize("config_text", [
    f'[roles]\nextended = ["U00000003"]\nowner = "{OWNER}"\n[relay]\napps = ["A00000001"]\n',  # full validation rejects it
    '[roles]\nowner = "U99999999"\n',  # another well-formed owner (round 3 A)
    '[roles]\nowner = "bad"\n',
    '[roles\n',
    None,
])
@pytest.mark.parametrize("entry", ["failure", "watchdog"])
def test_notice_recipient_is_always_the_fixed_sink(tmp_path, monkeypatch, fake_inbox, config_text, entry):
    # 17.12.2026 + round 3 A: the notifier and the watchdog record only to the
    # fixed coordinator sink; routes.toml content - a foreign owner included -
    # never steers it, and no DM goes out at all.
    created, _fail = fake_inbox
    if config_text is None:
        routing.ROUTES_FILE.unlink()
    else:
        routing.ROUTES_FILE.write_text(config_text)
    if entry == "failure":
        assert failure_notify.main(["hh-listener.service"]) == 0
        expected_text = "бот H_H упал: hh-listener.service"
    else:
        store = Store(tmp_path / ".local" / "state" / "hh" / "state.db", now=NOW)
        store.record_heartbeat(now=NOW - 301)
        assert watchdog.main(clock=lambda: NOW) == 0
        expected_text = STALE
    assert len(created) == 1
    assert expected_text in created[0]
    assert "hh-coordinator-key:" in created[0]


def test_given_gh_failure_when_notifier_runs_then_the_fallback_file_holds_the_notice(
        tmp_path, monkeypatch, fake_inbox, capsys):
    created, fail = fake_inbox
    fail["create"] = True
    assert failure_notify.main(["hh-listener.service"]) == 0  # recorded, not lost
    assert created == []
    fallback = tmp_path / ".local" / "state" / "hh" / "coordinator-inbox.jsonl"
    raw = fallback.read_text(encoding="utf-8")
    assert "hh-listener.service" in raw  # the code-built unit name survives unmasked
    mode = stat.S_IMODE(fallback.stat().st_mode)
    assert mode == 0o600


def test_given_unwritable_fallback_when_notifier_runs_then_exit_is_nonzero_and_output_is_plain(
        tmp_path, monkeypatch, fake_inbox, capsys):
    created, _fail = fake_inbox
    state_dir = tmp_path / ".local" / "state" / "hh"
    state_dir.mkdir(parents=True)
    (state_dir / "coordinator-inbox.jsonl").mkdir()  # a directory where the file must be
    assert failure_notify.main(["hh-listener.service"]) != 0
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "Не удалось отправить уведомление о сбое H_H.\n"
    assert created == []


def test_given_missing_db_when_watchdog_runs_then_the_fixed_sink_gets_one_record(tmp_path, monkeypatch, fake_inbox):
    created, _fail = fake_inbox
    assert watchdog.main(clock=lambda: NOW) == 0
    assert watchdog.main(clock=lambda: NOW + 300) == 0
    assert created == []
    assert watchdog.main(clock=lambda: NOW + 600) == 0
    assert len(created) == 1 and UNKNOWN in created[0]
    protected = []
    monkeypatch.setattr(config, "protect_listener", lambda: protected.append(True))
    assert watchdog.main(clock=lambda: NOW + 900) == 0
    assert protected == [True]  # even a run that does not send starts protected
    assert len(created) == 1


@pytest.fixture
def restart_tick(tmp_path, monkeypatch, fake_inbox, fake_restarts):
    created, _fail = fake_inbox
    path = tmp_path / ".local" / "state" / "hh" / "state.db"
    store = Store(path, now=NOW)

    def tick(offset, reading, *, stale=False, status=0):
        now = NOW + offset
        store.record_heartbeat(now=now - 301 if stale else now)
        fake_restarts.clear()
        fake_restarts.update(exit=0, timeout=False, stdout=b"", stderr=b"")
        fake_restarts.update(reading if isinstance(reading, dict) else {"stdout": f"{reading}\n".encode()})
        assert watchdog.main(clock=lambda: now) == status
        # The full record list so far, like the old posts list.
        return [line for body in created for line in body.splitlines()
                if not line.startswith("hh-coordinator-key:")]

    return tick


def test_given_fresh_heartbeats_when_counter_gains_three_then_only_one_dm(restart_tick):
    assert restart_tick(0, 10) == []  # first reading is not a restart
    assert restart_tick(300, 12) == []
    assert restart_tick(600, 13) == [RESTARTS]
    assert restart_tick(900, 14) == [RESTARTS]


@pytest.mark.parametrize("age,want", [(3599, [RESTARTS]), (3600, [])])
def test_given_old_restart_when_window_slides_then_exactly_one_hour_drops_out(restart_tick, age, want):
    assert restart_tick(0, 0) == []
    assert restart_tick(300, 1) == []
    assert restart_tick(300 + age, 3) == want


def test_given_counter_reset_when_it_rises_again_then_only_positive_increments_count(restart_tick):
    assert restart_tick(0, 10) == []
    assert restart_tick(300, 12) == []
    assert restart_tick(600, 0) == []
    assert restart_tick(900, 1) == [RESTARTS]


def test_given_alarm_when_last_restart_ages_out_then_next_loop_notifies(restart_tick):
    assert restart_tick(0, 0) == []
    assert restart_tick(300, 3) == [RESTARTS]
    assert restart_tick(600, 4) == [RESTARTS]
    assert restart_tick(3900, 4) == [RESTARTS]  # count drops below 3, but the episode continues
    assert restart_tick(4100, 6) == [RESTARTS]
    assert restart_tick(7700, 6) == [RESTARTS]
    assert restart_tick(8000, 9) == [RESTARTS, RESTARTS]


def test_given_stale_beat_and_restarts_when_both_due_then_both_notices_deliver(restart_tick):
    assert restart_tick(0, 0) == []
    assert restart_tick(300, 3, stale=True) == [STALE, RESTARTS]
    assert restart_tick(600, 4, stale=True) == [STALE, RESTARTS]


def test_given_restart_record_fails_when_both_due_then_retry_only_restart(restart_tick, monkeypatch):
    assert restart_tick(0, 0) == []
    submit = inbox_mod.Inbox.submit

    def reject_restart(self, key, title, body_lines, **kwargs):
        if any(text != STALE for text in body_lines):
            raise OSError("example.invalid")
        return submit(self, key, title, body_lines, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(inbox_mod.Inbox, "submit", reject_restart)
        assert restart_tick(300, 5, stale=True, status=1) == [STALE]
    assert restart_tick(600, 5, stale=True) == [
        STALE, "бот H_H перезапускался 5 раз за последний час — похоже, он падает",
    ]


def test_given_recovery_tick_when_restart_record_fails_then_recovery_and_window_survive(
        restart_tick, monkeypatch):
    # Given an outage that was already paged
    assert restart_tick(0, 0, stale=True) == [STALE]

    def reject_all(self, key, title, body_lines, **kwargs):
        raise OSError("example.invalid")

    # When the beat recovers on the tick whose restart record fails
    with monkeypatch.context() as patch:
        patch.setattr(inbox_mod.Inbox, "submit", reject_all)
        assert restart_tick(300, 3, status=1) == [STALE]
    # Then a new outage still pages, and the 3 restarts survive a counter reset
    assert restart_tick(600, 0, stale=True) == [STALE, STALE, RESTARTS]


def test_given_stale_record_fails_when_beat_recovers_and_counter_resets_then_restarts_still_alarm(
        restart_tick, monkeypatch):
    # Given a baseline reading
    assert restart_tick(0, 0) == []

    def reject_stale(self, key, title, body_lines, **kwargs):
        raise OSError("example.invalid")

    # When the outage notice fails on the tick that also sees 3 restarts
    with monkeypatch.context() as patch:
        patch.setattr(inbox_mod.Inbox, "submit", reject_stale)
        assert restart_tick(300, 3, stale=True, status=1) == []
    # Then the beat recovers and the counter resets, yet the 3 restarts alarm
    assert restart_tick(600, 0) == [RESTARTS]


def test_given_full_disk_when_beat_is_stale_then_owner_is_still_paged(tmp_path, monkeypatch):
    # Given a stale beat and a state file that cannot be written (disk full)
    store = Store(tmp_path / "state.db", now=NOW)
    store.record_heartbeat(now=NOW - 301)

    def full_disk(path, state):
        raise OSError(errno.ENOSPC, "example.invalid")

    monkeypatch.setattr(watchdog, "save_state", full_disk)
    sent = []
    # When the tick runs, Then the notice still goes out and the run fails visibly
    with pytest.raises(OSError):
        watchdog.check(tmp_path, now=NOW, notify=sent.append)
    assert sent == [STALE]


@pytest.mark.parametrize("failure", [
    {"exit": 127, "stdout": b"105", "launch_error": True},
    {"timeout": True, "stdout": b"105"},
    {"stdout": b"not an integer"},
    {"stdout": b"-1"},
])
def test_given_unreadable_counter_when_heartbeat_stales_then_baseline_survives(restart_tick, capsys, failure):
    assert restart_tick(0, 100) == []
    assert restart_tick(300, 102) == []
    assert restart_tick(600, failure | {"stderr": b"example.invalid"}, stale=True) == [STALE]
    assert capsys.readouterr().err == "watchdog: NRestarts unreadable\n"
    assert restart_tick(900, 103) == [STALE, RESTARTS]


def test_effective_deadline_takes_the_max_of_both_windows():
    """PR-1b R2 fix 6: work_busy_until is the dispatcher's OWN window; the
    deadline extends over whichever of the two ends later (both clamped to
    the turn cap from the beat)."""
    cap = watchdog.TURN_BUSY_CAP_S
    stale_end = 100.0 + watchdog.STALE_AFTER_S
    # a work window beyond the stale floor extends the deadline alone
    assert watchdog.effective_deadline(
        watchdog.Beat(beat_at=100.0, work_busy_until=100.0 + 400)) == 500.0
    # the work window ends later than a regular one -> the max of both wins
    assert watchdog.effective_deadline(
        watchdog.Beat(beat_at=100.0, busy_until=100.0 + 30, work_busy_until=100.0 + 400)) == 500.0
    # the regular window ends later -> it wins, the work one changes nothing
    assert watchdog.effective_deadline(
        watchdog.Beat(beat_at=100.0, busy_until=100.0 + cap, work_busy_until=100.0 + 400)) == 100.0 + cap
    # a work window alone is clamped to the turn cap like a regular one
    assert watchdog.effective_deadline(
        watchdog.Beat(beat_at=100.0, work_busy_until=100.0 + cap + 10)) == 100.0 + cap
    # the old shape (no work window) is unchanged
    assert watchdog.effective_deadline(
        watchdog.Beat(beat_at=100.0, busy_until=100.0 + 30)) == stale_end
    assert watchdog.effective_deadline(watchdog.Beat(beat_at=100.0)) == stale_end


def test_failed_unit_emits_relay_event(fake_inbox, tmp_path):
    assert failure_notify.main(["hh-listener.service"]) == 0
    root = tmp_path / ".local/state/hh"
    rows = [json.loads(line) for path in root.glob("audit-*.jsonl") for line in path.read_text().splitlines()]
    [event] = [row for row in rows if row["kind"] == "inbox-issue"]
    assert event["issue"] == 1
    assert event["key"].startswith("hh-coordinator-key: failure:hh-listener.service:")


def test_watchdog_pages_once_when_audit_file_is_unwritable(tmp_path, monkeypatch, fake_inbox):
    from tools.hh import audit as audit_mod

    created, _fail = fake_inbox
    state_dir = tmp_path / ".local" / "state" / "hh"
    store = Store(state_dir / "state.db", now=NOW)
    store.record_heartbeat(now=NOW - 301)

    def broken(self, kind, **fields):
        raise OSError("audit file is not writable")

    monkeypatch.setattr(audit_mod.Audit, "record", broken)
    assert watchdog.main(clock=lambda: NOW) == 0
    assert watchdog.main(clock=lambda: NOW + 300) == 0
    assert len(created) == 1 and STALE in created[0]
