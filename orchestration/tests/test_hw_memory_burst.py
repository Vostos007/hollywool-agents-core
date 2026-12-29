"""Exercise the request/expiry boundary, with no root, real cgroups or systemd jobs."""
import contextlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
G = 1024**3


@pytest.fixture
def rig(tmp_path):
    spec = importlib.util.spec_from_file_location("burst", ROOT / "root-scripts/hw_memory_burst.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class Host:
        now = 100
        current = 15*G
        timer = None
        fail_arm = False
        fail_write = None

        def __init__(self):
            self.identity = [123, "a" * 32]
            self.baseline = {"high": 16*G, "max": 18*G}
            self.values = self.baseline.copy()
            self.writes = []

        @contextlib.contextmanager
        def unit(self):
            yield self

        def snapshot(self):
            return self.identity.copy(), self.baseline.copy()

        def read(self, key):
            return self.current if key == "current" else self.values[key]

        def write(self, key, value):
            assert self.timer is not None, "no mutation before autonomous recovery is armed"
            if key == self.fail_write:
                raise OSError("test write failed")
            self.values[key] = value
            self.writes.append((key, value))

        def arm(self, timer, copy):
            assert copy.read_bytes() == Path(mod.__file__).read_bytes()
            if not self.fail_arm:
                self.timer = timer

        def timer_active(self, timer):
            return self.timer == timer

        def stop(self, timer):
            if self.timer == timer:
                self.timer = None

    host = Host()
    lease = mod.Lease(tmp_path / "state", host, clock=lambda: host.now)
    return mod, host, lease


def admit(high, *, new_max, host_reserve):
    assert (high, new_max, host_reserve) == (20*G, 22*G, 12*G)
    return True, "orca-worker.service"


def test_lease_applies_once_and_drains_at_fixed_expiry(rig):
    mod, host, lease = rig
    assert lease.request(admit, apply=False)["phase"] == "eligible"
    assert host.writes == [] and host.timer is None
    active = lease.request(admit, apply=True)
    assert active["phase"] == "active"
    assert host.writes == [("max", 22*G), ("high", 20*G)]
    assert active["before"] == {"max": 18*G, "high": 16*G}
    timer = host.timer
    with pytest.raises(mod.Refused, match="active"):
        lease.request(admit, apply=True)
    host.now += 899
    assert lease.restore(timer)["phase"] == "active"
    host.now += 1
    host.current = 19*G
    assert lease.restore(timer)["phase"] == "draining"
    assert host.writes[-1] == ("high", 16*G)
    assert host.values["max"] == 22*G
    with pytest.raises(mod.Refused, match="draining"):
        lease.request(admit, apply=True)
    host.current = 17*G
    assert lease.restore(timer)["phase"] == "restored"
    assert host.writes[-1] == ("max", 18*G)
    assert host.timer is None and host.values == host.baseline
    with pytest.raises(mod.Refused, match="cooldown"):
        lease.request(admit, apply=True)


def test_ceiling_and_true_preimage_are_independent(rig):
    mod, host, lease = rig
    host.baseline = host.values = {"high": 27*G, "max": 31*G}
    with pytest.raises(mod.Refused, match="fixed ceiling"):
        lease.request(admit, apply=True)
    assert host.timer is None and host.writes == []
    # Текущая база orca-worker.service 24/28 GiB + 4 GiB = 28/32 GiB в пределах потолка 30/34 GiB
    host.baseline = {"high": 24*G, "max": 28*G}
    host.values = host.baseline.copy()
    host.current = 20*G
    active = lease.request(lambda *a, **k: (True, "orca-worker.service"), apply=True)
    assert active["effective"] == {"high": 28*G, "max": 32*G}
    assert lease.restore(force=True)["effective"] == host.baseline


def test_spare_ram_is_rechecked_after_timer_is_armed(rig):
    mod, host, lease = rig

    def admission(*args, **kwargs):
        return host.timer is None, "insufficient spare host RAM"

    with pytest.raises(mod.Refused, match="insufficient spare host RAM"):
        lease.request(admission, apply=True)
    assert host.timer is not None and host.writes == []
    assert lease.restore(host.timer)["phase"] == "restored"


def test_preserves_admin_change_and_restores_unchanged_field(rig):
    _, host, lease = rig
    lease.request(admit, apply=True)
    host.baseline = {"high": 15*G, "max": 18*G}
    host.values["high"] = 15*G
    result = lease.restore(force=True)
    assert result["phase"] == "drift"
    assert host.values == host.baseline
    assert host.writes[-1] == ("max", 18*G)


def test_does_not_lower_hard_limit_past_an_admin_high(rig):
    _, host, lease = rig
    lease.request(admit, apply=True)
    host.values["high"] = 21*G
    assert lease.restore(force=True)["phase"] == "draining"
    assert host.values == {"high": 21*G, "max": 22*G}


def test_failed_timer_and_partial_apply(rig):
    mod, host, lease = rig
    host.fail_arm = True
    with pytest.raises(mod.Refused, match="timer"):
        lease.request(admit, apply=True)
    assert not host.writes
    # Retire the unused, unapplied intent without a cooldown.
    assert lease.restore(force=True)["phase"] == "restored"
    host.fail_arm = False
    host.fail_write = "high"
    with pytest.raises(OSError, match="write failed"):
        lease.request(admit, apply=True)
    assert host.values == {"high": 16*G, "max": 22*G}
    assert lease.restore(host.timer)["phase"] == "restored"
    assert host.values == host.baseline


def test_recreated_unit_and_corrupt_state_never_written(rig):
    mod, host, lease = rig
    lease.request(admit, apply=True)
    host.identity = [1234, "b" * 32]
    host.values = host.baseline.copy()
    assert lease.restore(force=True)["phase"] == "stale"
    assert len(host.writes) == 2
    (lease.directory / "lease.json").write_text('{"phase":"active"}')
    with pytest.raises(mod.Refused, match="invalid lease state"):
        lease.request(admit, apply=True)
    with pytest.raises(mod.Refused, match="invalid lease state"):
        lease.restore(force=True)
    assert len(host.writes) == 2


def test_each_orchestrator_discovers_same_read_only_entry():
    paths = (
        "tools/claude-plugins/hw-run/skills/memory-burst/SKILL.md",
        "tools/agy-plugins/hw-run/skills/hw-run-memory-burst/SKILL.md",
        "tools/codex-plugins/hw-run/skills/hw-run-memory-burst/SKILL.md",
    )
    for path in paths:
        instructions = (ROOT / path).read_text()
        assert "hw-permit memory-burst" in instructions
        assert "docs/HW_MEMORY_BURST.md" in instructions
        assert "coordinator" in instructions and "never invoke sudo" in instructions
        assert "allowed-tools" not in instructions


def test_same_unit_requests_share_one_nonblocking_lock(rig):
    mod, host, lease = rig
    with lease.lock(), pytest.raises(mod.Refused, match="busy"):
        mod.Lease(lease.directory, host).request(admit, apply=True)
    assert host.writes == [] and host.timer is None
    assert lease.request(admit, apply=True)["phase"] == "active"


def test_systemd_adapter_arms_repeating_system_timer_and_reads_it_back(rig, monkeypatch):
    mod, _, lease = rig
    commands = []
    name = "hw-memory-burst-1234567890abcdef"

    def system(*args):
        commands.append(args)
        if args[0].endswith("systemctl"):
            return f"Unit={name}.service\nActiveState=active\nNextElapseUSecMonotonic=15s\nSubState=waiting"
        return ""

    monkeypatch.setattr(mod, "system", system)
    host = mod.Host()
    host.arm(name, lease.pinned)
    assert host.timer_active(name)
    request, readback = commands
    assert request[:3] == ("/usr/bin/systemd-run", "--collect", f"--unit={name}")
    assert {"--on-active=15s", "--on-unit-inactive=15s", "--property=Type=oneshot"} <= set(request)
    assert request[-5:] == ("/usr/bin/python3", "-IB", str(lease.pinned), "reap", name)
    assert readback[-1] == name + ".timer" and "--user" not in request


def test_long_lease_keeps_its_own_expiry_and_default_cooldown(rig):
    mod, host, lease = rig
    active = lease.request(admit, apply=True, duration=3600)
    assert active["duration"] == 3600
    assert active["remaining_seconds"] > 3000
    timer = host.timer
    host.now += 3599
    assert lease.restore(timer)["phase"] == "active"
    host.now += 1
    host.current = 17*G
    assert lease.restore(timer)["phase"] == "restored"
    assert host.values == host.baseline
    with pytest.raises(mod.Refused, match="cooldown"):
        lease.request(admit, apply=True)
    assert lease.status(lease.load())["cooldown_remaining_seconds"] <= mod.DEFAULT_DURATION


def test_journal_duration_is_validated(rig):
    mod, host, lease = rig
    lease.request(admit, apply=True)
    state = json.loads((lease.directory / "lease.json").read_text())
    for broken in (59, 86401, "900"):
        state["duration"] = broken
        (lease.directory / "lease.json").write_text(json.dumps(state))
        with pytest.raises(mod.Refused, match="invalid lease state"):
            lease.restore(force=True)


def test_journal_without_duration_loads_with_the_default(rig):
    """Запись прежнего формата не должна заклинивать выдачу новой заявки."""
    mod, host, lease = rig
    lease.request(admit, apply=True)
    host.now += mod.DEFAULT_DURATION + 1
    assert lease.restore(host.timer)["phase"] == "restored"
    path = lease.directory / "lease.json"
    state = json.loads(path.read_text())
    state.pop("duration")
    path.write_text(json.dumps(state))
    loaded = lease.load()
    assert loaded["phase"] == "restored"
    assert loaded["duration"] == mod.DEFAULT_DURATION
    host.now = loaded["cooldown"] + 1
    assert lease.inspect(admit)["phase"] == "eligible"
