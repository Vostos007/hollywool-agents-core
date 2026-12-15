"""Conservative, run-scoped queue projection; native Tasks remain authoritative.

Facts are coordinator observations, not authorization tokens. This module does
not persist a queue, create Tasks, reserve capacity, or preempt active workers.
A projection expires after 60 seconds and is reconciled with a fresh native list.
"""
import json
import math

MAX_AGE = 60
ACTIVE = {"dispatched", "running", "active"}
TERMINAL = {"completed", "cancelled", "canceled", "accepted"}
STARTABLE = {"ready", "blocked", "failed"}

class FactsError(ValueError):
    pass

def _require(ok, message):
    if not ok:
        raise FactsError(message)

def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        # JSON integers are arbitrary precision; reject values outside the
        # finite numeric range instead of escaping the invalid-facts boundary.
        return False

def _closed(task):
    # Native task-update has no cancelled status: its documented cancellation
    # representation is failed + result=cancelled. Never age/retry that tombstone.
    result = task.get("result")
    return (task.get("status") in TERMINAL or
            (task.get("status") == "failed" and isinstance(result, str)
             and result.strip().lower() in {"cancelled", "canceled"}))

def _dependencies(task):
    raw = task.get("deps")
    try:
        deps = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return None
    return deps if isinstance(deps, list) and all(isinstance(d, str) for d in deps) else None

def decide(tasks, facts, *, run_id, now):
    """Return an advisory order and an optional single safe admission candidate."""
    _require(isinstance(facts, dict) and facts.get("schema") == 1, "invalid facts schema")
    _require(facts.get("run_id") == run_id, "facts Run mismatch")
    observed = facts.get("observed_at")
    _require(_number(observed) and 0 <= now - observed <= MAX_AGE,
             "facts stale or future-dated")
    _require(isinstance(facts.get("source"), str) and facts["source"].strip(),
             "facts source missing")
    limit = facts.get("max_fast_streak")
    _require(type(limit) is int and limit > 0, "finite positive fast-streak limit required")
    _require(isinstance(tasks, list), "native task list missing")
    native = {}
    for t in tasks:
        _require(isinstance(t, dict) and isinstance(t.get("id"), str)
                 and t["id"] and t.get("run_id") == run_id, "native Task/Run missing")
        _require(t["id"] not in native, "duplicate native Task ID")
        native[t["id"]] = t
    rows = facts.get("tasks")
    _require(isinstance(rows, dict), "task observations missing")
    active, closed, blocked, eligible = [], [], {}, []
    risk_unknown = False
    for id, t in native.items():
        status = t.get("status")
        _require(isinstance(status, str), "native status missing")
        if _closed(t):
            closed.append(id)
            continue
        f = rows.get(id)
        _require(isinstance(f, dict) and f.get("status") == status,
                 "missing or changed native status: " + id)
        risk = f.get("risk")
        _require(risk is None or isinstance(risk, str), "invalid risk observation")
        if risk not in ("ordinary", "confirmed_incident"):
            risk_unknown = True
        if status in ACTIVE:
            active.append(id)
            continue
        if status not in STARTABLE:
            blocked[id] = "unknown_native_status"
            continue
        reason = None
        if risk not in ("ordinary", "confirmed_incident"):
            reason = "unknown_risk"
        elif f.get("hold") is not False:
            reason = "hold_or_unknown"
        elif f.get("permission") != "allowed":
            reason = "permission_missing"
        elif f.get("capacity") != "available":
            reason = "capacity_missing"
        elif status in {"blocked", "failed"} and f.get("blocker_resolved") is not True:
            reason = "blocker_unresolved"
        deps = _dependencies(t)
        if not isinstance(deps, list) or any(
                not isinstance(dep, str) or native.get(dep, {}).get("status")
                not in {"completed", "accepted"} for dep in deps):
            reason = "dependency_unresolved_or_unknown"
        if reason:
            blocked[id] = reason
            continue
        _require(f.get("priority") in ("P0", "P1", "P2", "P3"), "priority missing: " + id)
        deadline = f.get("deadline")
        _require(deadline is None or _number(deadline), "invalid deadline: " + id)
        age = f.get("ready_since")
        _require(_number(age) and age <= now, "ready-since missing: " + id)
        for flag in ("started", "finish_small", "short_useful"):
            _require(type(f.get(flag)) is bool, "missing boolean " + flag + ": " + id)
        _require(not f["finish_small"] or f["started"], "finish-small requires started proof")
        unblocks = f.get("unblocks_started")
        _require(isinstance(unblocks, list) and all(isinstance(dep, str) and dep in native and dep != id
                         and not _closed(native[dep])
                         and id in (_dependencies(native[dep]) or [])
                         and isinstance(rows.get(dep), dict)
                         and rows[dep].get("started") is True for dep in unblocks)
                 and len(set(unblocks)) == len(unblocks),
                 "invalid started dependency projection: " + id)
        eligible.append(id)

    history = facts.get("fast_completions")
    _require(isinstance(history, list), "consecutive fast completion evidence missing")
    seen, previous = set(), -math.inf
    for event in history:
        _require(isinstance(event, dict), "invalid completion evidence")
        id, when = event.get("task"), event.get("completed_at")
        _require(isinstance(id, str) and id not in seen
                 and native.get(id, {}).get("status") in {"completed", "accepted"}
                 and event.get("kind") in ("finish_small", "short_useful")
                 and isinstance(event.get("source"), str) and event["source"].strip()
                 and _number(when) and previous <= when <= now,
                 "unproved fast completion")
        seen.add(id)
        previous = when

    def impact(id):
        f = rows[id]
        return (f["risk"] != "confirmed_incident", f["priority"],
                f["deadline"] if f["deadline"] is not None else math.inf)
    def category(id):
        f = rows[id]
        return (0 if f["finish_small"] else
                1 if len(f["unblocks_started"]) >= 2 else
                2 if f["short_useful"] else 3)
    ordered = sorted(eligible, key=lambda id: (impact(id), category(id), rows[id]["ready_since"]))
    reason = "ranked"
    if ordered and len(history) >= limit:
        comparable = [id for id in ordered if impact(id) == impact(ordered[0])]
        oldest = min(comparable, key=lambda id: rows[id]["ready_since"])
        # Confirmed dependency-unblocking is retained as a contract exception.
        if (oldest != ordered[0] and rows[oldest]["ready_since"] < rows[ordered[0]]["ready_since"]
                and len(rows[ordered[0]]["unblocks_started"]) < 2):
            ordered.remove(oldest)
            ordered.insert(0, oldest)
            reason = "aging_after_fast_streak"
    selected = ordered[0] if ordered else None
    if risk_unknown:
        selected, reason = None, "unknown_risk"
    elif active:
        higher_risk = any(rows[id].get("risk") == "confirmed_incident" for id in ordered) and all(
            rows[id].get("risk") == "ordinary" for id in active)
        selected = None
        reason = "safe_handoff_required" if higher_risk else "keep_active"
    return {"run_id": run_id, "observed_at": observed, "source": facts["source"],
            "ordered": ordered, "selected": selected, "reason": reason,
            "active": active, "blocked": blocked, "closed": closed,
            "scope": "run", "advisory": True,
            "deferred": {id: {"reason": reason if active or risk_unknown else "ranked_behind_selected",
                              "resume": "reconcile_on_task_dependency_deadline_risk_or_capacity_change"}
                         for id in ordered if id != selected}}

