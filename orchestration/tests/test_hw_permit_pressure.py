"""Adaptive host-pressure admission for kind tests (13.12).

When the host memory PSI (/proc/pressure/memory, line full, field avg60) is at or
above the threshold (default 20%), kind tests admission changes in two ways:

1. the CI load-ceiling relief (CI_MAX_LOAD_PER_CORE) is off: the existing normal
   ceiling (MAX_LOAD_PER_CORE * cores) is required even from CI-priority waiters;
2. a CI-priority waiter without its own plan/claim does not add parallelism:
   it does not start while another CI-priority test holds a slot (an orphan
   CI record counts); the first one is admitted when every existing guard and
   the normal load ceiling pass. The existing queue precedence (p.13) is not
   inverted: a slot CI wins over local waiters is taken as before, and local
   waiters keep their existing rules. In the saturated regime (load above the
   normal ceiling) no new test of any priority starts, because the load gate
   itself blocks admission.

Below the threshold, or with unknown/malformed/nonfinite pressure, behavior is
unchanged. The decision and the measured pressure are shown in the wait line,
the timeout message and `hw-permit status`.

Everything here runs on a fake slot dir, a fake pressure file and real decision
logic; no real locks, no real work beyond short-lived marker children.
"""
from __future__ import annotations

import fcntl
import importlib.util
import io
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MODULE = REPO / "orchestration" / "hw_permit.py"

# Observed on the host during the incident: some avg60 61.69, full avg60 39.66.
PRESSURE_BODY = (
    "some avg10=60.14 avg60=61.69 avg300=60.31 total=94826719928\n"
    "full avg10=43.73 avg60=39.66 avg300=31.08 total=42991515208\n"
)


def _load():
    spec = importlib.util.spec_from_file_location("hw_permit_pressure", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def hw(tmp_path, monkeypatch):
    for var in ("GITHUB_ACTIONS", "GITHUB_REPOSITORY", "GITHUB_RUN_ID",
                "HW_PERMIT_HELD", "HW_PERMIT_PRIORITY", "HW_PERMIT_REQUIRE_PLAN",
                "HW_PERMIT_RESERVE_MB", "HW_PERMIT_URGENT_RESERVE_MB",
                "HW_PERMIT_OWN_CGROUP"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HW_PERMIT_SLOTS_TESTS", "3")
    monkeypatch.setenv("HW_PERMIT_MIN_MEM_MB", "1")
    # CPU/IO PSI and the cgroup capacity chain are not under test here.
    monkeypatch.setenv("HW_PERMIT_MAX_CPU_PSI", "10000")
    monkeypatch.setenv("HW_PERMIT_TESTS_MAX_CPU_PSI", "10000")
    monkeypatch.setenv("HW_PERMIT_REQUIRE_CPU_PSI", "0")
    monkeypatch.setenv("HW_PERMIT_MAX_IO_PSI", "0")
    proc = tmp_path / "proc"
    (proc / "pressure").mkdir(parents=True)
    mod = _load()
    monkeypatch.setattr(mod, "PROC_PRESSURE_MEMORY", proc / "pressure" / "memory")
    mod.SLOT_DIR.mkdir(parents=True)
    monkeypatch.setattr(mod, "_memory_capacity", lambda kind=None: (None, None, []))
    monkeypatch.setattr(mod, "_meminfo_fields", lambda *a, **k: {"MemAvailable": 80_000_000})
    monkeypatch.setattr(mod, "_cpu_pressure_psi", lambda: 0.0)
    monkeypatch.setattr(mod, "_io_pressure_psi", lambda: 0.0)
    monkeypatch.setattr(mod, "_slot_held_by_ancestor", lambda kind: None)
    return mod


def _write_pressure(hw, body: str | None) -> None:
    if body is None:
        hw.PROC_PRESSURE_MEMORY.unlink(missing_ok=True)
    else:
        hw.PROC_PRESSURE_MEMORY.write_text(body, encoding="utf-8")


def _ci(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "ci")


def _high_load(hw) -> float:
    """Above the normal ceiling (2x), still under the CI relief (3x): the exact
    zone where the CI load bypass decides. Scales with the host core count."""
    return 2.0 * hw.MAX_LOAD_PER_CORE * (os.cpu_count() or 1)


def _low_load(hw) -> float:
    return 0.5 * hw.MAX_LOAD_PER_CORE * (os.cpu_count() or 1)


def _hold(hw, fds, index=0, priority="local"):
    """Live foreign holder on a tests slot: flock + record (same pattern as the
    repo-limit suite); pid is this test process, so the holder is alive.
    priority mirrors the field grants now write into holder records."""
    fd = os.open(hw._slot_path("tests", index), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    fds.append(fd)
    hw._write_json(hw._holder_path("tests", index), {
        "cmd": "foreign pytest", "kind": "tests", "slot": index,
        "pid": os.getpid(), "cwd": "/x", "priority": priority,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    })
    return fd


def _release_holder(hw, fd, index=0):
    os.close(fd)
    hw._holder_path("tests", index).unlink(missing_ok=True)


# --- reader: full avg60 of the host pressure file -------------------------------


def test_reader_parses_full_avg60(hw):
    _write_pressure(hw, PRESSURE_BODY)
    assert hw._host_mem_full_psi() == pytest.approx(39.66)


@pytest.mark.parametrize("body", [
    None,                      # no file: unknown
    "",                        # empty file
    "some avg60=61.69 total=0\n",            # no full line
    "full avg10=43.73 avg300=31.08 total=0\n",  # full without avg60
    "full avg60=nonsense total=0\n",         # malformed
    "full avg60=nan total=0\n",              # nonfinite
    "full avg60=inf total=0\n",              # nonfinite
    "full avg60=-inf total=0\n",             # nonfinite
    "full avg60=101 total=0\n",              # out of range
    "full avg60=-1 total=0\n",               # out of range
])
def test_reader_unknown_keeps_existing_behavior(hw, body):
    _write_pressure(hw, body)
    assert hw._host_mem_full_psi() is None


def test_resources_reports_measured_pressure(hw, monkeypatch):
    monkeypatch.setattr(hw, "_load1", lambda: _high_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    res = hw.resources("tests")
    assert res["host_mem_psi"] == pytest.approx(39.66)
    assert res["load_ok"] is False
    _write_pressure(hw, None)
    assert hw.resources("tests")["host_mem_psi"] is None


# --- admission: CI relief vs normal load ceiling --------------------------------


def _gate_timeout_message(hw, kind="tests", timeout=0.4):
    """acquire until PermitTimeout; returns the message text."""
    with pytest.raises(hw.PermitTimeout) as exc:
        fd, index = hw.acquire(kind, ["synthetic"], timeout_s=timeout,
                               sleep=lambda _: None)
        hw.release(kind, index, fd)
    return str(exc.value)


def test_below_threshold_ci_relief_unchanged(hw, monkeypatch):
    monkeypatch.setattr(hw, "_load1", lambda: _high_load(hw))
    _write_pressure(hw, "full avg60=19.99 total=0\n")
    _ci(hw, monkeypatch)
    fd, index = hw.acquire("tests", ["synthetic"], timeout_s=3,
                           sleep=lambda _: None)
    hw.release("tests", index, fd)


def test_unknown_pressure_ci_relief_unchanged(hw, monkeypatch):
    monkeypatch.setattr(hw, "_load1", lambda: _high_load(hw))
    _write_pressure(hw, None)  # no file: unknown
    _ci(hw, monkeypatch)
    fd, index = hw.acquire("tests", ["synthetic"], timeout_s=3,
                           sleep=lambda _: None)
    hw.release("tests", index, fd)


def test_high_pressure_requires_normal_load_even_for_ci(hw, monkeypatch):
    """CI waits above the normal ceiling, then runs below it."""
    monkeypatch.setattr(hw, "_load1", lambda: _high_load(hw))
    _write_pressure(hw, PRESSURE_BODY)  # full avg60 39.66 >= 20
    _ci(hw, monkeypatch)
    message = _gate_timeout_message(hw)
    assert "host mem psi 39.66 >= 20" in message
    assert not list(hw.SLOT_DIR.glob("tests-*.json"))  # nothing was taken
    # Pressure stays high; the load drops below the normal ceiling -> admitted.
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    fd, index = hw.acquire("tests", ["synthetic"], timeout_s=3,
                           sleep=lambda _: None)
    hw.release("tests", index, fd)


def test_local_priority_at_high_pressure_uses_same_normal_ceiling(hw, monkeypatch):
    monkeypatch.setattr(hw, "_load1", lambda: _high_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    message = _gate_timeout_message(hw)  # local never had the CI relief
    assert "host mem psi 39.66 >= 20" in message


def test_lane_kind_ignores_host_pressure(hw, monkeypatch):
    """The gate is tests-only; lane keeps its existing load-free admission."""
    monkeypatch.setattr(hw, "_load1", lambda: _high_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    fd, index = hw.acquire("lane", ["synthetic"], timeout_s=3,
                           sleep=lambda _: None)
    hw.release("lane", index, fd)


# --- admission: serialization while a tests slot is held ------------------------


def test_high_pressure_serializes_until_holder_leaves(hw, monkeypatch, tmp_path):
    """No premature execution while the slot is held; one execution after."""
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))  # normal ceiling passes
    _write_pressure(hw, PRESSURE_BODY)
    _ci(hw, monkeypatch)
    holder_fd = _hold(hw, fds := [], priority="ci")
    marker = tmp_path / "marker"
    cmd = [sys.executable, "-c",
           f"open({str(marker)!r}, 'a').write('x\\n')"]
    out = {}

    def work():
        out["result"] = hw.run_result("tests", cmd, timeout_s=15)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    time.sleep(1.2)  # a full wait round with the default 1s sleep
    assert not marker.exists()  # no premature execution under serialization
    assert out == {}
    _release_holder(hw, holder_fd)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert out["result"] == (0, False)  # ran, not an admission timeout
    assert marker.read_text() == "x\n"  # single execution


def test_first_admission_needs_only_existing_guards_and_normal_load(hw, monkeypatch):
    """With every slot free, high pressure alone does not block the first test."""
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    fd, index = hw.acquire("tests", ["synthetic"], timeout_s=3,
                           sleep=lambda _: None)
    hw.release("tests", index, fd)


def test_serialization_timeout_names_the_holder(hw, monkeypatch):
    """Timeout under high pressure with a held slot names serialization, not
    just the pressure note."""
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    _ci(hw, monkeypatch)
    holder_fd = _hold(hw, fds := [], priority="ci")
    try:
        message = _gate_timeout_message(hw)
    finally:
        _release_holder(hw, holder_fd)
    assert "host mem psi 39.66 >= 20" in message
    assert "сериализация" in message


def test_orphan_ci_record_counts_as_held(hw, monkeypatch):
    """An orphan CI holder record (dead pid, live unconfirmed group) keeps the
    gate shut: the slot is not proven free, so no second CI test starts."""
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    _ci(hw, monkeypatch)
    hw._write_json(hw._holder_path("tests", 1), {
        "cmd": "gone pytest", "kind": "tests", "slot": 1,
        "pid": 2**27, "pgid": os.getpgid(0), "cwd": "/x", "priority": "ci",
        "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    })
    try:
        assert hw._read_holder("tests", 1)["orphan"] is True
        message = _gate_timeout_message(hw)
    finally:
        hw._holder_path("tests", 1).unlink(missing_ok=True)
    assert "сериализация" in message


# --- execution semantics through run_result -------------------------------------


def test_admission_timeout_is_distinct_from_command_failure(hw, monkeypatch, tmp_path):
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    marker = tmp_path / "marker"
    # (a) admission wait times out (pressure high, a tests slot is held,
    # CI priority): rc 124, admission_timeout=True, the command never ran
    _ci(hw, monkeypatch)
    _write_pressure(hw, PRESSURE_BODY)
    holder_fd = _hold(hw, fds := [], priority="ci")
    try:
        rc, admission = hw.run_result(
            "tests", [sys.executable, "-c", f"open({str(marker)!r}, 'w')"], timeout_s=0.4)
        assert (rc, admission) == (124, True)
        assert not marker.exists()
    finally:
        _release_holder(hw, holder_fd)
    # (b) the gate passes and the command itself exits 124: admission_timeout=False
    _write_pressure(hw, "full avg60=5 total=0\n")
    rc, admission = hw.run_result(
        "tests", [sys.executable, "-c",
                  f"open({str(marker)!r}, 'w'); raise SystemExit(124)"], timeout_s=5)
    assert (rc, admission) == (124, False)
    assert marker.exists()


def test_failure_propagates_after_admission(hw, monkeypatch, tmp_path):
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    rc, admission = hw.run_result(
        "tests", [sys.executable, "-c", "raise SystemExit(3)"], timeout_s=10)
    assert (rc, admission) == (3, False)
    # the failed holder released the slot: the next test is admitted (as the first)
    fd, index = hw.acquire("tests", ["synthetic"], timeout_s=3,
                           sleep=lambda _: None)
    hw.release("tests", index, fd)


def test_local_waiter_admits_alongside_local_holder_under_pressure(hw, monkeypatch):
    """Scope guard: local waiters keep their existing rules under high pressure
    (normal ceiling passes, a free slot exists -> admitted on another slot)."""
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    holder_fd = _hold(hw, fds := [], priority="local")
    try:
        fd, index = hw.acquire("tests", ["synthetic"], timeout_s=3,
                               sleep=lambda _: None)
        hw.release("tests", index, fd)
        assert index != 0
    finally:
        _release_holder(hw, holder_fd, index=0)


def test_queue_precedence_survives_pressure(hw, monkeypatch):
    """Scope guard: a CI slot won by queue precedence over local holders is
    taken as before under high pressure (p.13 is not inverted)."""
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    _ci(hw, monkeypatch)
    holder_fd = _hold(hw, fds := [], priority="local")
    try:
        fd, index = hw.acquire("tests", ["synthetic"], timeout_s=3,
                               sleep=lambda _: None)
        hw.release("tests", index, fd)
        assert index != 0
    finally:
        _release_holder(hw, holder_fd, index=0)


# --- visibility: wait line, timeout text and status -----------------------------


def test_wait_announce_shows_pressure_decision(hw, monkeypatch):
    monkeypatch.setattr(hw, "_load1", lambda: _high_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    _ci(hw, monkeypatch)
    stream = io.StringIO()
    monkeypatch.setattr(hw, "ANNOUNCE_SEC", 0)
    with pytest.raises(hw.PermitTimeout):
        hw.acquire("tests", ["synthetic"], announce=stream, timeout_s=0.4,
                   sleep=lambda _: None)
    assert "жду слот tests" in stream.getvalue()
    assert "host mem psi 39.66 >= 20" in stream.getvalue()


def test_wait_announce_shows_serialization(hw, monkeypatch):
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    _ci(hw, monkeypatch)
    holder_fd = _hold(hw, fds := [], priority="ci")
    stream = io.StringIO()
    monkeypatch.setattr(hw, "ANNOUNCE_SEC", 0)
    try:
        with pytest.raises(hw.PermitTimeout):
            hw.acquire("tests", ["synthetic"], announce=stream, timeout_s=0.4,
                       sleep=lambda _: None)
    finally:
        _release_holder(hw, holder_fd)
    assert "сериализация" in stream.getvalue()
    assert "держат" in stream.getvalue()


def test_status_json_carries_pressure(hw, monkeypatch, capsys):
    _write_pressure(hw, PRESSURE_BODY)
    assert hw.cmd_status(json_output=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["resources"]["host_mem_psi"] == pytest.approx(39.66)


def test_status_text_shows_decision_only_when_gating(hw, monkeypatch, capsys):
    _write_pressure(hw, PRESSURE_BODY)
    assert hw.cmd_status() == 0
    out = capsys.readouterr().out
    assert "host mem psi 39.66%" in out
    assert "tests по обычному потолку, один CI без резерва" in out
    capsys.readouterr()
    _write_pressure(hw, "full avg60=5 total=0\n")
    assert hw.cmd_status() == 0
    out = capsys.readouterr().out
    assert "host mem psi 5%" in out
    assert "tests по обычному потолку" not in out
    capsys.readouterr()
    _write_pressure(hw, None)
    assert hw.cmd_status() == 0
    assert "host mem psi" not in capsys.readouterr().out


def test_safe_status_schema_stays_fixed_and_status_json_is_never_nonfinite(hw, monkeypatch, capsys):
    """safe-status keeps its exact reviewed schema (no new keys); the plain
    status JSON carries the pressure, always finite-or-null."""
    hw.PROC_PRESSURE_MEMORY.write_text("full avg60=nan total=0\n", encoding="utf-8")
    assert hw.cmd_safe_status() == 0
    payload = json.loads(capsys.readouterr().out)
    assert "host_mem_psi" not in payload["resources"]
    assert hw.cmd_status(json_output=True) == 0
    assert json.loads(capsys.readouterr().out)["resources"]["host_mem_psi"] is None


def test_concurrent_ci_winner_is_seen_inside_admission_lock(hw, monkeypatch):
    """A competing grant between slot selection and admission must win only once."""
    from contextlib import contextmanager

    _ci(hw, monkeypatch)
    _write_pressure(hw, PRESSURE_BODY)
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    original = hw._repo_admission
    winner = []
    attempts = []

    @contextmanager
    def race(*args, **kwargs):
        if not attempts:
            _hold(hw, winner, index=2, priority="ci")
        attempts.append(1)
        with original(*args, **kwargs) as allowed:
            yield allowed

    def recover(_):
        assert len(winner) == 1
        assert len(list(hw._waiters_dir("tests").glob("*.json"))) == 1
        _release_holder(hw, winner.pop(), index=2)

    monkeypatch.setattr(hw, "_repo_admission", race)
    try:
        fd, index = hw.acquire("tests", ["racing"], sleep=recover, timeout_s=5)
        hw.release("tests", index, fd)
        assert len(attempts) == 2
    finally:
        if winner:
            _release_holder(hw, winner.pop(), index=2)


def test_pressure_blocked_ci_does_not_reserve_last_slot(hw, monkeypatch):
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    _ci(hw, monkeypatch)
    other = hw._wait_here("tests", ["queued-ci"]).rename(hw._waiters_dir("tests") / "peer.json")
    monkeypatch.setattr(hw, "_my_priority", lambda: "local")
    first = _hold(hw, [], index=0, priority="ci")
    second = _hold(hw, [], index=1)
    try:
        assert hw._ci_admissible("tests", other.parent / "local.json") == 1
        fd, idx = hw.acquire("tests", ["local"], timeout_s=2)
        hw.release("tests", idx, fd)
        assert idx == 2 and other.exists()
        _release_holder(hw, first)
        first = None
        assert hw._ci_admissible("tests", other.parent / "local.json", serialize_ci=True) == 1
    finally:
        if first is not None:
            _release_holder(hw, first)
        _release_holder(hw, second, index=1)
        other.unlink(missing_ok=True)


def test_urgent_keeps_reserved_access_below_normal_ceiling(hw, monkeypatch):
    monkeypatch.setattr(hw, "_load1", lambda: _low_load(hw))
    _write_pressure(hw, PRESSURE_BODY)
    first = _hold(hw, [], priority="ci")
    try:
        fd, idx = hw.acquire("tests", ["urgent"], timeout_s=2, urgent=True)
        hw.release("tests", idx, fd)
        assert idx != 0
    finally:
        _release_holder(hw, first)


def test_pressure_recovery_preserves_ticket_and_runs_once(hw, monkeypatch, tmp_path):
    """The same submission waits at the threshold and executes after recovery."""
    _ci(hw, monkeypatch)
    monkeypatch.setattr(hw, "_load1", lambda: _high_load(hw))
    _write_pressure(hw, "full avg60=20.00 total=1\n")
    marker = tmp_path / "completed"
    ticket = []
    original = hw.acquire

    def recover(_):
        assert not marker.exists()
        path, = hw._waiters_dir("tests").glob("*.json")
        ticket.append((path.name, path.stat().st_ino, path.stat().st_mtime_ns))
        assert len(ticket) <= 3
        if len(ticket) == 3:
            _write_pressure(hw, "full avg60=19.99 total=2\n")

    def acquire(*args, **kwargs):
        return original(*args, sleep=recover, **kwargs)

    monkeypatch.setattr(hw, "acquire", acquire)
    cmd = [sys.executable, "-c", f"open({str(marker)!r}, 'a').write('done')"]
    assert hw.run_result("tests", cmd, timeout_s=10) == (0, False)
    assert len(ticket) == 3 and len(set(ticket)) == 1
    assert marker.read_text() == "done"
    assert not list(hw._waiters_dir("tests").glob("*.json"))
    assert not hw._live_holders("tests")
