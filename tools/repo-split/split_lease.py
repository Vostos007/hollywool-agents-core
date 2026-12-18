"""Single-claim lease for a local package queue. Never authorizes publication."""
import fcntl
import json
import secrets

from transfer_packages import atomic_save

LEASE = 900
STALL = 1800


def tick(root, action, token, facts, now):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = root / "watch.json"
    with (root / "watch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = json.loads(state.read_bytes()) if state.exists() else {}
        if action != "check":
            if not token or token != old.get("token") or now >= old["until"]:
                raise ValueError("expired or foreign work claim")
            if action == "claim":
                if old.get("claimed"):
                    return False
                old.update(claimed=True, misses=0, until=now + LEASE)
            elif not old.get("claimed"):
                raise ValueError("unclaimed work")
            elif action == "heartbeat":
                old["until"] = now + LEASE
            else:
                old.pop("token")
                old["until"] = now + (STALL if action == "limited" else 0)
            atomic_save(state, old)
            return True

        # No worker output or 'completed' chat status is evidence of progress.
        gap = None if facts is None else [facts[k]["gap"] for k in ("current", "baseline")]
        last = old.get("progress_at", now)
        best = old.get("best")
        if gap is not None and (best is None or sum(gap) < sum(best)):
            best, last = gap, now
        stalled = now - last >= STALL
        if facts is None:
            reason = "reconcile"
        elif facts["ready"]:
            reason = "verify hosted tests, installation and resource evidence"
        else:
            reason = "change strategy" if stalled else "resume"
        # Tolerate wall clock moving backwards. Do not steal a live lease.
        if now < old.get("until", 0) <= now + STALL:
            return False
        # After two unattended wakeups, probe cheaply until the next half hour.
        misses = old.get("misses", 0) + 1 if old.get("token") else 0
        delay = STALL if misses >= 2 else 300
        atomic_save(state, dict(token=secrets.token_hex(16), until=now + delay,
                                progress_at=last, best=best, gap=gap, reason=reason,
                                misses=misses, checked_at=now))
        return True
