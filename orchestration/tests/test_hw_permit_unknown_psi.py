"""Strict CPU admission uses temporary cgroups and never launches real work."""
import io
import sys
from pathlib import Path

import pytest

from orchestration.tests.test_hw_permit_mem_reaper import _load, hw


@pytest.fixture()
def strict_hw(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_REQUIRE_CPU_PSI", "1")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "local")
    mod = _load()
    monkeypatch.setattr(
        mod, "_meminfo_fields", lambda: {"MemAvailable": 8_000_000}
    )
    return mod


def _pressure(hw):
    return hw.CGROUP_ROOT / "system.slice/example-worker.service/cpu.pressure"


@pytest.mark.parametrize("body", [
    None,
    "not PSI\n",
    "some avg10=0 total=0\n",
    "full avg60=0 total=0\n",
    "some avg60=nan total=0\n",
    "some avg60=inf total=0\n",
    "some avg60=-1 total=0\n",
    "some avg60=101 total=0\n",
])
def test_unknown_psi_blocks_new_admission(strict_hw, body):
    if body is not None:
        _pressure(strict_hw).write_text(body)
    res = strict_hw.resources()
    assert res["cpu_psi"] is None
    assert res["cpu_ok"] is False
    with pytest.raises(strict_hw.PermitTimeout, match="cpu psi unknown"):
        fd, index = strict_hw.acquire("lane", ["synthetic"], timeout_s=0)
        strict_hw.release("lane", index, fd)
    assert not list(strict_hw.SLOT_DIR.glob("lane-*.json"))
    assert not list(strict_hw.SLOT_DIR.glob("lane.waiters/*.json"))


def test_unreadable_psi_is_unknown(strict_hw, monkeypatch):
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path == _pressure(strict_hw):
            raise PermissionError("synthetic denied pressure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    assert strict_hw.resources()["cpu_ok"] is False


@pytest.mark.parametrize("kind", ["tests", "lane", "review"])
def test_ci_cannot_bypass_unknown_psi(strict_hw, monkeypatch, tmp_path, kind):
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "ci")
    marker = tmp_path / "must-not-run"
    rc, admission_timeout = strict_hw.run_result(
        kind,
        [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
        timeout_s=0,
    )
    assert (rc, admission_timeout) == (124, True)
    assert not marker.exists()


def test_missing_service_blocks_admission(strict_hw):
    strict_hw.PROC_CGROUP.write_text("0::/app.slice/synthetic.scope\n")
    service = _pressure(strict_hw).parent
    for path in service.iterdir():
        path.unlink()
    service.rmdir()
    with pytest.raises(strict_hw.PermitTimeout, match="cpu psi unknown"):
        fd, index = strict_hw.acquire("lane", ["synthetic"], timeout_s=0)
        strict_hw.release("lane", index, fd)


def test_unknown_wait_recovers_and_reports_reason(strict_hw, monkeypatch):
    stream = io.StringIO()
    monkeypatch.setattr(strict_hw, "ANNOUNCE_SEC", 0)
    sleeps = []

    def recover(_):
        sleeps.append(1)
        assert len(sleeps) == 1
        _pressure(strict_hw).write_text("some avg60=0 total=0\n")

    fd, index = strict_hw.acquire(
        "lane", ["synthetic"], announce=stream, sleep=recover, timeout_s=5
    )
    try:
        assert sleeps == [1]
        assert "cpu psi unknown" in stream.getvalue()
        assert strict_hw.WAIT_LINE_RE.search(stream.getvalue())
    finally:
        strict_hw.release("lane", index, fd)


def test_unknown_does_not_revoke_existing_ancestor_slot(strict_hw, monkeypatch):
    monkeypatch.setattr(strict_hw, "_slot_held_by_ancestor", lambda kind: 0)
    monkeypatch.setattr(
        strict_hw, "resources",
        lambda: pytest.fail("existing admitted work must not be readmitted"),
    )
    assert strict_hw.acquire("tests", ["existing"]) == (None, 0)


def test_nested_service_path_uses_known_pressure(strict_hw):
    service = _pressure(strict_hw).parent
    for group in (service / "nested", service / "nested/worker"):
        group.mkdir()
        for name, value in (("high", "max"), ("max", "max"), ("current", "0")):
            (group / f"memory.{name}").write_text(value)
    strict_hw.PROC_CGROUP.write_text(
        "0::/system.slice/example-worker.service/nested/worker\n"
    )
    _pressure(strict_hw).write_text("some avg60=5 total=0\n")
    fd, index = strict_hw.acquire("lane", ["synthetic"], timeout_s=0)
    strict_hw.release("lane", index, fd)


@pytest.mark.parametrize("take_slot", [True, False])
def test_command_runs_once_only_after_pressure_recovers(strict_hw, tmp_path, take_slot):
    marker = tmp_path / "effects"
    command = [
        sys.executable, "-c",
        f"from pathlib import Path; Path({str(marker)!r}).open('a').write('effect\\n')",
    ]
    assert strict_hw.run_result(
        "lane", command, take_slot=take_slot, timeout_s=0
    ) == (124, True)
    assert not marker.exists()
    _pressure(strict_hw).write_text("some avg60=0 total=0\n")
    assert strict_hw.run_result(
        "lane", command, take_slot=take_slot, timeout_s=0
    ) == (0, False)
    assert marker.read_text() == "effect\n"
    assert not list(strict_hw.SLOT_DIR.glob("lane-*.json"))
    assert not list(strict_hw.SLOT_DIR.glob("lane.waiters/*.json"))


def test_strict_mode_retains_ci_policy_for_known_pressure(strict_hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "ci")
    _pressure(strict_hw).write_text("some avg60=25 total=0\n")
    fd, index = strict_hw.acquire("tests", ["synthetic"], timeout_s=0)
    strict_hw.release("tests", index, fd)
