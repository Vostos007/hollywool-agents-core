"""Listener startup guards: the Socket Mode client never leaks its exception text.

Finding A4: the app token rides in the SocketModeClient, and an exception
whose text carries it must surface as a type name only — no traceback, no
message, no token in the output.
"""
import logging
import os
import sys
import threading
import types

import pytest

from tools.hh import listener
from hh_fakes import FAKE_APP, FAKE_BOT


@pytest.fixture
def secrets(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", FAKE_BOT)
    monkeypatch.setenv("SLACK_APP_TOKEN", FAKE_APP)
    return secrets


@pytest.fixture
def offline_home(monkeypatch, tmp_path):
    # A short HOME: AF_UNIX socket paths are limited to 108 bytes and the
    # hh-say socket lives under HOME.
    short = tmp_path.parent / f"hh-{os.getpid()}"
    short.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(short))
    # Keep work runtime/handoff roots inside the test home so main() never
    # tries to publish into /opt or /example on hosts without those paths.
    orig_load_routes = listener.load_routes

    def _isolated_routes(path):
        routes = orig_load_routes(path)
        work = dict(routes.get("work") or {})
        work["runtime_root"] = str(tmp_path / "work-runtime")
        work["handoff_root"] = str(tmp_path / "work-handoff")
        return {**routes, "work": work}

    monkeypatch.setattr(listener, "load_routes", _isolated_routes)
    yield short
    import shutil

    shutil.rmtree(short, ignore_errors=True)


class FakeWeb:
    def auth_test(self):
        return {"user_id": "UBOT"}


def install_fake_sdk(monkeypatch, *, connect_raises=None, ctor_raises=None):
    """Put a fake slack_sdk into sys.modules; listener.main imports lazily."""
    slack_sdk = types.ModuleType("slack_sdk")

    class WebClient:
        def __init__(self, token=None, retry_handlers=None):
            self.token = token
            assert retry_handlers == []  # The SDK must not resend before read-back.

        def auth_test(self):
            return {"user_id": "UBOT"}

    slack_sdk.WebClient = WebClient

    socket_mode = types.ModuleType("slack_sdk.socket_mode")

    class SocketModeClient:
        def __init__(self, app_token=None, web_client=None):
            if ctor_raises:
                raise ctor_raises
            self.app_token = app_token
            self.socket_mode_request_listeners = []

        def connect(self):
            if connect_raises:
                raise connect_raises

    socket_mode.SocketModeClient = SocketModeClient
    monkeypatch.setitem(sys.modules, "slack_sdk", slack_sdk)
    monkeypatch.setitem(sys.modules, "slack_sdk.socket_mode", socket_mode)


def test_given_web_constructor_secret_exception_when_starting_then_log_only_type(secrets, offline_home, monkeypatch, caplog):
    install_fake_sdk(monkeypatch)

    def fail(**kwargs):
        raise ValueError(f"secret {FAKE_BOT}")

    monkeypatch.setattr(sys.modules['slack_sdk'], 'WebClient', fail)
    with caplog.at_level(logging.ERROR):
        assert listener.main() == 4
    assert 'ValueError' in caplog.text
    assert FAKE_BOT not in caplog.text


def test_connect_failure_logs_only_the_type_never_the_token(secrets, offline_home, monkeypatch, caplog):
    # Given the socket handshake fails with an exception whose text carries the app token
    install_fake_sdk(monkeypatch, connect_raises=ValueError(f"bad header: {FAKE_APP} trailing"))
    # When the listener starts
    with caplog.at_level(logging.ERROR):
        rc = listener.main()
    # Then it stops with a dedicated code and the log names the type only
    assert rc == 5
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "ValueError" in joined
    assert FAKE_APP not in joined and FAKE_BOT not in joined
    assert "bad header" not in joined
    assert "Traceback" not in caplog.text


def test_client_constructor_failure_is_guarded_too(secrets, offline_home, monkeypatch, caplog):
    install_fake_sdk(monkeypatch, ctor_raises=RuntimeError(f"no socket apps for {FAKE_APP}"))
    with caplog.at_level(logging.ERROR):
        rc = listener.main()
    assert rc == 5
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "RuntimeError" in joined and FAKE_APP not in joined


def test_socket_startup_failure_stops_the_inbox_worker(secrets, offline_home, monkeypatch):
    # Finding R2-6 + round 3 D: a guarded startup failure must leave no
    # live hh-inbox thread — the worker starts only after the socket is
    # up, so every early-return path returns with the worker stopped and
    # joined. Three consecutive failed startups accumulate nothing.
    install_fake_sdk(monkeypatch, ctor_raises=RuntimeError("no socket apps"))
    for _ in range(3):
        monkeypatch.setenv("SLACK_BOT_TOKEN", FAKE_BOT)  # main() consumes them
        monkeypatch.setenv("SLACK_APP_TOKEN", FAKE_APP)
        assert listener.main() == 5
        assert not [t for t in threading.enumerate() if t.name == "hh-inbox"]


def test_socket_startup_failure_with_queued_leftovers_leaves_no_worker(secrets, offline_home, monkeypatch):
    # Round 3 D, the drain-at-startup root: queued leftovers must not drag
    # a worker thread past a failed startup — the drain begins only after
    # the socket is up; the rows stay durably queued for the next run.
    install_fake_sdk(monkeypatch, ctor_raises=RuntimeError("no socket apps"))
    from tools.hh import store as store_mod

    store_mod.Store(offline_home / ".local" / "state" / "hh" / "state.db").enqueue("general", {"text": "demo"})
    assert listener.main() == 5
    assert not [t for t in threading.enumerate() if t.name == "hh-inbox"]
    assert store_mod.Store(offline_home / ".local" / "state" / "hh" / "state.db").queue_length("general") == 1


def test_socket_startup_failure_leaves_no_blocked_connection_handler(secrets, offline_home, monkeypatch):
    # Round 5, review finding 2 (repro: rc 5, accept alive: False, handler
    # alive: True): a client connected before the failed handshake has its
    # handler blocked in recv(); main() must shut that connection down and
    # join its handler, so no handler thread outlives the failed startup.
    import socket as socket_mod

    sock_path = offline_home / ".local" / "state" / "hh" / "runtime" / "hh-say.sock"
    probes = []

    class GatedSocketModeClient:
        def __init__(self, app_token=None, web_client=None):
            self.socket_mode_request_listeners = []

        def connect(self):
            probe = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
            probe.connect(str(sock_path))  # accepted; the handler blocks in recv()
            probes.append(probe)
            for _ in range(150):
                if any(t.name == "hh-say-conn" for t in threading.enumerate()):
                    break
                threading.Event().wait(0.02)
            raise ValueError("handshake failed")

    slack_sdk = types.ModuleType("slack_sdk")

    class WebClient:
        def __init__(self, token=None, retry_handlers=None):
            assert retry_handlers == []

        def auth_test(self):
            return {"user_id": "UBOT"}

    slack_sdk.WebClient = WebClient
    socket_mode = types.ModuleType("slack_sdk.socket_mode")
    socket_mode.SocketModeClient = GatedSocketModeClient
    monkeypatch.setitem(sys.modules, "slack_sdk", slack_sdk)
    monkeypatch.setitem(sys.modules, "slack_sdk.socket_mode", socket_mode)
    monkeypatch.setenv("SLACK_BOT_TOKEN", FAKE_BOT)  # main() consumes them
    monkeypatch.setenv("SLACK_APP_TOKEN", FAKE_APP)
    before = set(threading.enumerate())
    assert listener.main() == 5
    try:
        assert not [t for t in threading.enumerate() if t.name == "hh-say-conn"]
        assert [t for t in threading.enumerate() if t not in before] == []
    finally:
        for probe in probes:
            probe.close()


def test_socket_startup_failure_stops_and_joins_hh_say(secrets, offline_home, monkeypatch):
    # Round 4, review finding 3 (repro: rc 5, hh-say alive after main: True):
    # main() stopped hh-say without joining it, and the blocked accept() never
    # returned. The finally must stop AND bounded-join every started thread,
    # and the stop must wake the listening socket so the serve thread exits.
    install_fake_sdk(monkeypatch, ctor_raises=RuntimeError("no socket apps"))
    monkeypatch.setenv("SLACK_BOT_TOKEN", FAKE_BOT)  # main() consumes them
    monkeypatch.setenv("SLACK_APP_TOKEN", FAKE_APP)
    before = set(threading.enumerate())
    assert listener.main() == 5
    leftovers = [t for t in threading.enumerate() if t not in before]
    assert leftovers == []  # nothing outlives main(), hh-say included
    assert not (offline_home / ".local/state/hh/runtime/hh-say.sock").exists()


def test_given_dead_accept_thread_when_listener_runs_then_it_stops_beating_and_exits_nonzero(secrets, offline_home, monkeypatch):
    # Round 9, review finding 1 (repro: the accept thread died, the listener
    # kept writing heartbeats and the watchdog never noticed): an unexpected
    # exception that ends the hh-say accept thread must stop the heartbeat
    # and make main() return non-zero, so Restart=always / OnFailure and the
    # watchdog both see it. No silent half-alive state.
    import sqlite3
    import time as time_mod

    import socket as socket_mod

    from tools.hh import sayd as sayd_mod

    install_fake_sdk(monkeypatch)
    monkeypatch.setenv("SLACK_BOT_TOKEN", FAKE_BOT)  # main() consumes them
    monkeypatch.setenv("SLACK_APP_TOKEN", FAKE_APP)
    db_path = offline_home / ".local" / "state" / "hh" / "state.db"
    sock_path = offline_home / ".local" / "state" / "hh" / "runtime" / "hh-say.sock"
    exploded = threading.Event()
    died = {"at": None}
    original_track = sayd_mod.LiveHandlers.track

    def exploding_track(self, conn, thread):
        if not exploded.is_set():
            exploded.set()
            died["at"] = time_mod.time()
            raise ValueError("boom")
        return original_track(self, conn, thread)

    monkeypatch.setattr(sayd_mod.LiveHandlers, "track", exploding_track)
    # main() may run outside the main thread here; its SIGTERM handler is
    # not what this test exercises.
    monkeypatch.setattr("signal.signal", lambda *a, **k: None)
    monkeypatch.setattr(listener, "TICKET_RETRY_S", 0.05)

    def read_beat():
        try:
            db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                return db.execute("SELECT beat_at FROM heartbeat WHERE singleton = 1").fetchone()
            finally:
                db.close()
        except sqlite3.Error:
            return None

    result = []
    runner = threading.Thread(target=lambda: result.append(listener.main()), daemon=True)
    runner.start()
    client = None
    try:
        deadline = time_mod.monotonic() + 15  # the listener is alive and beating
        while time_mod.monotonic() < deadline and read_beat() is None:
            threading.Event().wait(0.02)
        assert read_beat() is not None, "the listener never wrote a heartbeat"
        client = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
        client.connect(str(sock_path))  # one request kills the accept thread
        assert exploded.wait(5)
        runner.join(30)
        assert not runner.is_alive(), "main() did not return after hh-say died"
        assert result == [6]
        row = read_beat()
        assert row is not None
        assert row[0] <= died["at"] + 1.0, "a heartbeat was written after hh-say died"
    finally:
        if client is not None:
            client.close()
        runner.join(30)


def test_given_fd_exhausted_accept_when_listener_runs_then_it_stops_beating_and_exits_nonzero(secrets, offline_home, monkeypatch):
    # Round 10, review finding 1 (repro: rc still-running, accept alive
    # False, is_dead False, beats around death): a persistent OSError(EMFILE)
    # used to end the accept loop through a plain break - nobody accepted any
    # more, heartbeats kept coming and systemd saw a running process. The
    # bounded retries must give up and mark hh-say dead: the heartbeat stops
    # and main() returns 6.
    import errno as errno_mod
    import sqlite3
    import time as time_mod

    import socket as socket_mod

    from tools.hh import sayd as sayd_mod

    install_fake_sdk(monkeypatch)
    monkeypatch.setenv("SLACK_BOT_TOKEN", FAKE_BOT)  # main() consumes them
    monkeypatch.setenv("SLACK_APP_TOKEN", FAKE_APP)
    db_path = offline_home / ".local" / "state" / "hh" / "state.db"
    sock_path = offline_home / ".local" / "state" / "hh" / "runtime" / "hh-say.sock"
    monkeypatch.setattr(sayd_mod, "ACCEPT_RETRY_LIMIT", 3)
    monkeypatch.setattr(sayd_mod, "ACCEPT_RETRY_BACKOFF_S", 0.01)
    monkeypatch.setattr(sayd_mod, "ACCEPT_RETRY_BACKOFF_MAX_S", 0.02)
    died = {"at": None}
    original_mark_dead = sayd_mod.LiveHandlers.mark_dead

    def marking_dead(self):
        if died["at"] is None:
            died["at"] = time_mod.time()
        original_mark_dead(self)

    monkeypatch.setattr(sayd_mod.LiveHandlers, "mark_dead", marking_dead)
    original_make_listener = sayd_mod.make_listener
    failing = threading.Event()
    wrappers = []

    class GatedEmfileAccept:
        """Real listener; once the gate is set every accept() raises EMFILE."""

        def __init__(self, sock):
            self._sock = sock

        def accept(self):
            if failing.is_set():
                raise OSError(errno_mod.EMFILE, "accept failing (fictional)")
            return self._sock.accept()

        def __getattr__(self, name):
            return getattr(self._sock, name)

    def emfile_listener(path):
        wrapper = GatedEmfileAccept(original_make_listener(path))
        wrappers.append(wrapper)
        return wrapper

    monkeypatch.setattr(sayd_mod, "make_listener", emfile_listener)
    # main() may run outside the main thread here; its SIGTERM handler is
    # not what this test exercises.
    monkeypatch.setattr("signal.signal", lambda *a, **k: None)
    monkeypatch.setattr(listener, "TICKET_RETRY_S", 0.05)

    def read_beat():
        try:
            db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                return db.execute("SELECT beat_at FROM heartbeat WHERE singleton = 1").fetchone()
            finally:
                db.close()
        except sqlite3.Error:
            return None

    result = []
    runner = threading.Thread(target=lambda: result.append(listener.main()), daemon=True)
    runner.start()
    probe = None
    try:
        deadline = time_mod.monotonic() + 15  # the listener is alive and beating
        while time_mod.monotonic() < deadline and read_beat() is None:
            threading.Event().wait(0.02)
        assert read_beat() is not None, "the listener never wrote a heartbeat"
        assert wrappers, "sayd.start never created the listener"
        failing.set()
        # A blocked in-flight accept() only returns once a client arrives;
        # the probe wakes it so the NEXT accept() raises EMFILE.
        probe = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
        probe.connect(str(sock_path))
        deadline = time_mod.monotonic() + 5
        while time_mod.monotonic() < deadline and died["at"] is None:
            threading.Event().wait(0.02)
        assert died["at"] is not None, "the persistent EMFILE never killed hh-say"
        runner.join(30)
        assert not runner.is_alive(), "main() did not return after hh-say died"
        assert result == [6]
        row = read_beat()
        assert row is not None
        assert row[0] <= died["at"] + 1.0, "a heartbeat was written after hh-say died"
    finally:
        if probe is not None:
            probe.close()
        runner.join(30)
