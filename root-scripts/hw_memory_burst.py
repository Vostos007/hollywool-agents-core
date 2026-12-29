"""Root-side lease for the one HWwork cgroup. Only reviewed entry scripts call this."""

import argparse
import fcntl
import importlib.util
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path

GIB = 1024**3
DELTA = 4 * GIB
# Владелец 29.12.2026: база orca-worker.service поднята до 24/28 GiB после переноса CI на hw-ci;
# потолок займа 30/34 GiB покрывает +4 GiB от базы 24/28 (28/32) с запасом до 26/30 (30/34).
CEILING = {"high": 30 * GIB, "max": 34 * GIB}
HOST_RESERVE = 12 * GIB
DEFAULT_DURATION = 15 * 60
MIN_DURATION = 60
MAX_DURATION = 24 * 60 * 60
TICK = 15
UNIT = "orca-worker.service"
GROUP = "/system.slice/" + UNIT
DIRECTORY = Path("/run/hw-memory-burst")
REVIEWED = Path("/var/lib/hw-root-apply/repo/root-scripts/hw_memory_burst.py")
TIMER_PREFIX = "hw-memory-burst-"
FIELDS = ("high", "max")
OPEN = os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
LIVE = ("applying", "active", "draining")
DONE = ("restored", "drift", "stale")


class Refused(RuntimeError):
    pass


def boot_seconds():
    return int(time.clock_gettime(time.CLOCK_BOOTTIME))


def system(*args):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True, timeout=10,
                          env={"PATH": "/usr/bin:/bin", "LANG": "C"}).stdout.strip()


def properties(unit, *keys):
    lines = system("/usr/bin/systemctl", "show", "--all", *(f"--property={x}" for x in keys), unit)
    return dict(line.split("=", 1) for line in lines.splitlines() if "=" in line)


def bytes_or_unlimited(raw):
    if raw in ("max", "infinity"):
        return None
    if not re.fullmatch(r"[0-9]{1,20}", raw):
        raise Refused("invalid memory measurement")
    return int(raw)


class Host:
    @contextmanager
    def unit(self):
        # Hold a descriptor so removal/recreation cannot redirect a write to a new cgroup.
        fd = os.open("/sys/fs/cgroup" + GROUP, os.O_RDONLY | os.O_DIRECTORY | OPEN)
        try:
            yield Cgroup(fd)
        finally:
            os.close(fd)

    def arm(self, name, pinned):
        system("/usr/bin/systemd-run", "--collect", f"--unit={name}",
               f"--on-active={TICK}s", f"--on-unit-inactive={TICK}s",
               "--timer-property=AccuracySec=1s", "--property=Type=oneshot",
               "--property=TimeoutStartSec=30s", "--", "/usr/bin/python3", "-IB",
               str(pinned), "reap", name)

    def timer_active(self, name):
        values = properties(name + ".timer", "ActiveState", "Unit", "NextElapseUSecMonotonic", "SubState")
        return (values.get("ActiveState") == "active" and values.get("Unit") == name + ".service"
                and (values.get("NextElapseUSecMonotonic") not in (None, "", "0", "infinity")
                     or values.get("SubState") == "running"))

    def stop(self, name):
        # A nonexistent timer is normal after a refused arm or an earlier successful stop.
        if properties(name + ".timer", "LoadState", "ActiveState").get("ActiveState") == "active":
            system("/usr/bin/systemctl", "stop", name + ".timer")


class Cgroup:
    def __init__(self, fd):
        self.fd = fd

    def snapshot(self):
        p = properties(UNIT, "InvocationID", "ControlGroup", "MemoryHigh", "MemoryMax", "ActiveState")
        identifier = p.get("InvocationID", "")
        if (p.get("ControlGroup") != GROUP or p.get("ActiveState") != "active"
                or not re.fullmatch(r"[0-9a-f]{32}", identifier) or identifier == "0" * 32):
            raise Refused("worker unit not active in its expected cgroup")
        inode = os.fstat(self.fd).st_ino
        if os.stat("/sys/fs/cgroup" + GROUP, follow_symlinks=False).st_ino != inode:
            raise FileNotFoundError("worker cgroup was replaced")
        configured = {key: bytes_or_unlimited(p.get("Memory" + key.title(), "")) for key in FIELDS}
        return [inode, identifier], configured

    def read(self, key):
        fd = os.open("memory." + key, os.O_RDONLY | OPEN, dir_fd=self.fd)
        with os.fdopen(fd, "r", encoding="ascii") as stream:
            return bytes_or_unlimited(stream.read(64).strip())

    def write(self, key, value):
        fd = os.open("memory." + key, os.O_WRONLY | OPEN, dir_fd=self.fd)
        try:
            raw = str(value).encode("ascii")
            if os.write(fd, raw) != len(raw):
                raise OSError(f"incomplete memory.{key} write")
        finally:
            os.close(fd)
        if self.read(key) != value:
            raise Refused(f"memory.{key} readback did not match")


def atomic_file(path, data, mode=0o600):
    fd, filename = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
        os.replace(filename, path)
    finally:
        Path(filename).unlink(missing_ok=True)


def check_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise Refused("lease directory must be private and owned by the operator")


class Lease:
    def __init__(self, directory, host, clock=boot_seconds):
        self.directory = directory
        self.host = host
        self.clock = clock
        self.pinned = directory / "restore.py"
        self.journal = directory / "lease.json"

    @contextmanager
    def lock(self):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        check_directory(self.directory)
        fd = os.open(self.directory / "lock", os.O_CREAT | os.O_RDWR | OPEN, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Refused("memory lease lock busy; retry status later") from exc
            yield
        finally:
            os.close(fd)

    def load(self):
        try:
            check_directory(self.directory)
            fd = os.open(self.journal, os.O_RDONLY | OPEN)
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise Refused("invalid lease state; inspect the root journal")
                state = json.loads(stream.read(4096))
                # Журналы прежних версий срока не хранили: тогда он всегда был DEFAULT_DURATION.
                # Без дописи старая запись навсегда заклинивает загрузку и любая заявка получает отказ.
                if isinstance(state, dict):
                    state.setdefault("duration", DEFAULT_DURATION)
        except FileNotFoundError:
            return None
        except (ValueError, UnicodeError) as exc:
            raise Refused("invalid lease state; inspect the root journal") from exc
        try:
            before, target = state["before"], state["target"]
            node, invocation = state["identity"]
            if not (state["version"] == 1 and state["phase"] in LIVE + DONE
                    and re.fullmatch(TIMER_PREFIX + r"[0-9a-f]{16}", state["timer"])
                    and type(node) is int and node > 0 and re.fullmatch(r"[0-9a-f]{32}", invocation)
                    and set(before) == set(target) == set(FIELDS)
                    and all(type(before[k]) is int and 0 < before[k] == target[k] - DELTA
                            and type(target[k]) is int and target[k] <= CEILING[k] for k in FIELDS)
                    and before["max"] - before["high"] >= GIB
                    and all(isinstance(state[k], list) and len(state[k]) == len(set(state[k]))
                            and set(state[k]) <= set(FIELDS) for k in ("pending", "drift"))
                    and type(state.get("duration")) is int
                    and MIN_DURATION <= state["duration"] <= MAX_DURATION
                    and all(type(state[k]) is int and 0 <= state[k] <= self.clock() + MAX_DURATION
                            for k in ("expires", "cooldown"))):
                raise ValueError("unexpected lease fields")
        except (KeyError, TypeError, ValueError) as exc:
            raise Refused("invalid lease state; inspect the root journal") from exc
        return state

    def save(self, state):
        atomic_file(self.journal, json.dumps(state, sort_keys=True).encode("utf-8") + b"\n")

    def inspect(self, admission, duration=DEFAULT_DURATION):
        state = self.load()
        if state is not None and (state["phase"] in LIVE or self.clock() < state["cooldown"]):
            return self.status(state)
        return self.request(admission, apply=False, duration=duration)

    def status(self, state):
        if state is None:
            return {"phase": "idle"}
        result = {**state, "timer_active": self.host.timer_active(state["timer"]),
                  "remaining_seconds": max(0, state["expires"] - self.clock()),
                  "cooldown_remaining_seconds": max(0, state["cooldown"] - self.clock())}
        try:
            with self.host.unit() as unit:
                result["current"] = unit.read("current")
                result["effective"] = {key: unit.read(key) for key in FIELDS}
                result["identity_matches"] = unit.snapshot()[0] == state["identity"]
                if state["phase"] == "draining" and "max" in state["pending"]:
                    result["waiting_for"] = drain_blocker(result["effective"]["high"], result["current"], state)
        except (FileNotFoundError, Refused) as exc:
            result["unit_status"] = str(exc)
        return result

    def request(self, admission, *, apply, duration=DEFAULT_DURATION):
        with self.lock() if apply else nullcontext():
            old = self.load()
            if old and old["phase"] in LIVE:
                raise Refused(f"existing memory lease is {old['phase']}; no stacking or extension")
            if old and self.clock() < old["cooldown"]:
                raise Refused("memory lease cooldown is still in effect")
            with self.host.unit() as unit:
                identity, before = unit.snapshot()
                if any(before[k] is None or before[k] <= 0 or unit.read(k) != before[k] for k in FIELDS):
                    raise Refused("configured limits and live finite high/max must match")
                if before["max"] - before["high"] < GIB:
                    raise Refused("preimage high/max lacks a safe drain margin")
                target = {key: before[key] + DELTA for key in FIELDS}
                if any(target[k] > CEILING[k] for k in FIELDS):
                    raise Refused("burst would exceed the fixed ceiling")

                def check_capacity():
                    ok, reason = admission(target["high"], new_max=target["max"], host_reserve=HOST_RESERVE)
                    if not ok:
                        raise Refused(reason)

                check_capacity()
                if not apply:
                    return {"phase": "eligible", "before": before, "target": target,
                            "duration_seconds": duration}
                if old:
                    self.host.stop(old["timer"])
                source = Path(__file__).read_bytes()
                atomic_file(self.pinned, source, 0o700)
                if self.pinned.read_bytes() != source:
                    raise Refused("pinned recovery copy did not match")
                state = {"version": 1, "phase": "applying", "identity": identity,
                         "before": before, "target": target, "duration": duration,
                         "expires": self.clock() + duration,
                         "timer": TIMER_PREFIX + uuid.uuid4().hex[:16], "pending": [], "drift": [], "cooldown": 0}
                self.save(state)
                self.host.arm(state["timer"], self.pinned)
                if not self.host.timer_active(state["timer"]):
                    raise Refused("restore timer did not arm; no limits changed")
                # Time elapsed arming PID 1; take another spare-capacity snapshot before mutation.
                check_capacity()
                for key in reversed(FIELDS):
                    if not self.host.timer_active(state["timer"]):
                        raise Refused("recovery timer lost; inspect pending lease")
                    if unit.snapshot() != (identity, before) or unit.read(key) != before[key]:
                        raise Refused(f"admin drift before applying memory.{key}")
                    state["pending"].append(key)
                    self.save(state)
                    unit.write(key, target[key])
                if (unit.snapshot() != (identity, before)
                        or any(unit.read(key) != target[key] for key in FIELDS)):
                    raise Refused("worker changed during apply; timer will reconcile")
                result = self.status(state)
                if not (result["timer_active"] and result.get("identity_matches") and result.get("effective") == target):
                    raise Refused("apply readback failed; inspect pending lease")
                state["phase"] = "active"
                self.save(state)
                return {**result, **state}

    def restore(self, timer=None, *, force=False):
        with self.lock():
            state = self.load()
            if not state or (timer and timer != state["timer"]):
                if timer:
                    self.host.stop(timer)
                return {"phase": "idle"}
            if state["phase"] in DONE:
                self.host.stop(state["timer"])
                return state
            if not state["pending"] and state["phase"] == "applying":
                return self.finish(state, "restored", cooldown=False)
            if state["phase"] != "active" or force or self.clock() >= state["expires"]:
                state["phase"] = "draining"
                self.save(state)
            try:
                with self.host.unit() as unit:
                    return self.restore_unit(unit, state)
            except FileNotFoundError:
                # ENOENT on a vanished cgroup is safe; a missing controller file is not.
                try:
                    with self.host.unit() as unit:
                        if unit.snapshot()[0] == state["identity"]:
                            raise Refused("controller file unavailable; retrying recovery")
                except FileNotFoundError:
                    pass
                return self.finish(state, "stale")

    def restore_unit(self, unit, state):
        ident, configured = unit.snapshot()
        if ident != state["identity"]:
            return self.finish(state, "stale")
        before, target = state["before"], state["target"]
        if state["phase"] == "active":
            if configured == before and all(unit.read(key) == target[key] for key in FIELDS):
                return state
            state["phase"] = "draining"
            self.save(state)
        for key in FIELDS:
            if key not in state["pending"]:
                continue
            ident, configured = unit.snapshot()
            if ident != state["identity"]:
                return self.finish(state, "stale")
            live = unit.read(key)
            if configured[key] != before[key] or live not in (before[key], target[key]):
                state["drift"].append(key)  # relinquish this field; do not fight the admin
            elif live == target[key]:
                if key == "max" and drain_blocker(unit.read("high"), unit.read("current"), state):
                    return self.status(state)
                unit.write(key, before[key])
            state["pending"].remove(key)
            self.save(state)
        return self.finish(state, "drift" if state["drift"] else "restored")

    def finish(self, state, phase, *, cooldown=True):
        state["phase"] = phase
        state["cooldown"] = self.clock() + DEFAULT_DURATION if cooldown else 0
        self.save(state)
        self.host.stop(state["timer"])
        return self.status(state)


def drain_blocker(high, current, state):
    safe = state["before"]["max"] - GIB
    if high is None or high > safe:
        return "memory.high"
    if current is None or current > safe:
        return "memory.current"
    return None


def reviewed_admission():
    # Never load the user's installed binary, environment thresholds, or module search path as root.
    for key in tuple(os.environ):
        if key.startswith("HW_PERMIT_") or key == "GITHUB_ACTIONS":
            del os.environ[key]
    path = Path(__file__).resolve().parents[1] / "orchestration" / "hw_permit.py"
    spec = importlib.util.spec_from_file_location("reviewed_hw_permit", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.memory_burst_blocker


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("request", "preview", "status", "revoke", "reap"))
    parser.add_argument("timer", nargs="?")
    parser.add_argument("--seconds", type=int, default=DEFAULT_DURATION)
    args = parser.parse_args()
    if args.seconds is None or not MIN_DURATION <= args.seconds <= MAX_DURATION:
        parser.error(f"--seconds must be within {MIN_DURATION}..{MAX_DURATION}")
    expected = REVIEWED if args.action in ("request", "preview") else DIRECTORY / "restore.py"
    if os.geteuid() != 0 or socket.gethostname() != "hw-work" or Path(__file__).resolve() != expected:
        parser.error("requires the existing reviewed root entry on HWwork")
    if ((args.timer is not None) != (args.action == "reap")
            or args.timer is not None and not re.fullmatch(TIMER_PREFIX + r"[0-9a-f]{16}", args.timer)):
        parser.error("invalid recovery timer")
    lease = Lease(DIRECTORY, Host())
    try:
        if args.action == "request":
            result = lease.request(reviewed_admission(), apply=True, duration=args.seconds)
        elif args.action == "preview":
            result = lease.inspect(reviewed_admission(), duration=args.seconds)
        elif args.action == "status":
            result = lease.status(lease.load())
        else:
            result = lease.restore(args.timer, force=args.action == "revoke")
        print(json.dumps(result, sort_keys=True))
        return 0
    except (Refused, OSError, subprocess.SubprocessError) as exc:
        print(f"memory-burst: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
