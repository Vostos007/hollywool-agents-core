"""Admit nightly pytest through the same resource pool as the full CI shards."""

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


CAPACITY_RC = 75  # EX_TEMPFAIL: слот не получен, pytest не запускался (124 — запускался и не уложился)
RUN_MAX_S = 30 * 60   # сам прогон вместе с минутой на завершение дерева процессов
WAIT_MAX_S = 60 * 60  # ожидание слота сверх времени прогона


def execute(permit, budget, args, now):
    if 6 <= now.hour < 23:
        return 124
    # Reserve shutdown time for the process tree. Queue time counts against the
    # same wall clock budget, even across a daylight saving transition.
    end = now.replace(hour=6, minute=0, second=0, microsecond=0)
    if now.hour == 23:
        end += timedelta(days=1)
    budget = min(budget, int(end.timestamp() - now.timestamp()))
    # Всё, что сверх полного прогона, уходит на очередь; малому бюджету — прежняя доля.
    wait = max(min(300, budget // 4), min(WAIT_MAX_S, budget - RUN_MAX_S))
    runtime = min(RUN_MAX_S, budget - wait) - 60
    if runtime <= 0:
        return 124
    permit.NIGHT_CACHE_FREE = True
    return _run_admitted(permit, [sys.executable, "-m", "pytest", *args], wait, runtime, CAPACITY_RC)


def _run_admitted(permit, command, wait, runtime, deferred_rc=None):
    plan = permit.plan_add("tests", "night:hw-run", repo="hollywool-agents", estimate_s=runtime)
    rc, waiting = permit.run_result(
        "tests",
        command,
        plan_token=plan["id"],
        timeout_s=wait,
        max_runtime_s=runtime,
    )
    if waiting:
        print("Nightly tests deferred while waiting for capacity.", file=sys.stderr)
        return rc if deferred_rc is None else deferred_rc
    return rc


def _owned_slots(permit, pid):
    for slot in range(permit.SLOTS["tests"]):
        record = permit._read_record("tests", slot)
        if record and record.get("pid") == pid:
            yield slot


def admission_child(permit, owner_pid):
    if owner_pid in permit._ancestor_pids(os.getpid()):
        for slot in _owned_slots(permit, owner_pid):
            if permit._slot_lock_held("tests", slot):
                print(f"Hollywool Agents tests slot {slot} granted to PID {owner_pid}.")
                return 0
    print("Hollywool Agents admission smoke did not observe its own tests permit.", file=sys.stderr)
    return 1


def admission_smoke(permit):
    """Prove ordinary tests admission with a fixed, tiny workload."""
    pid = os.getpid()
    command = [sys.executable, "-I", str(Path(__file__).resolve()), "--admission-child", str(pid)]
    rc = _run_admitted(permit, command, 300, 30)
    if rc:
        return rc
    if next(_owned_slots(permit, pid), None) is not None:
        print("Hollywool Agents admission smoke permit remains held.", file=sys.stderr)
        return 1
    print(f"Hollywool Agents tests permit released by PID {pid}.")
    return 0


def main(permit, argv):
    if argv == ["--admission-smoke"]:
        return admission_smoke(permit)
    try:
        if len(argv) == 2 and argv[0] == "--admission-child":
            return admission_child(permit, int(argv[1]))
        budget = int(argv[0])
    except (ValueError, IndexError):
        print("Usage: hw_night_tests.py [--admission-smoke | BUDGET PYTEST_ARGS...]", file=sys.stderr)
        return 2
    return execute(permit, budget, argv[1:], datetime.now(ZoneInfo("Europe/Paris")))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "orchestration"))
    import hw_permit

    sys.exit(main(hw_permit, sys.argv[1:]))
