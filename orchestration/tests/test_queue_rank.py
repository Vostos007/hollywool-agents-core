"""Run-scoped projection ranks native tasks; never grants permission or preempts."""
from copy import deepcopy
import pytest
from orchestration import queue_rank

NOW = 1000

def task(id, **kw):
    return dict(id=id, run_id="run", status="ready", deps="[]", **kw)

def facts(ids):
    return {"schema": 1, "run_id": "run", "observed_at": NOW,
            "source": "coordinator/native-readback", "max_fast_streak": 2,
            "fast_completions": [], "tasks": {
                id: {"status": "ready", "risk": "ordinary", "priority": "P2",
                     "deadline": None, "ready_since": 100, "started": False, "finish_small": False,
                     "unblocks_started": [], "short_useful": False,
                     "hold": False, "permission": "allowed", "capacity": "available",
                     "blocker_resolved": False} for id in ids}}

def decide(tasks, f):
    return queue_rank.decide(tasks, f, run_id="run", now=NOW)

def test_finish_before_quick_then_old():
    ts = [task("old"), task("quick"), task("finish")]
    f = facts(["old", "quick", "finish"])
    f["tasks"]["finish"].update(finish_small=True, started=True)
    f["tasks"]["quick"]["short_useful"] = True
    assert decide(ts, f)["ordered"] == ["finish", "quick", "old"]

def test_confirmed_incident_and_deadline_override_finish():
    ts = [task("finish"), task("urgent"), task("incident")]
    f = facts([t["id"] for t in ts])
    f["tasks"]["finish"].update(finish_small=True, started=True)
    f["tasks"]["urgent"]["deadline"] = 1100
    f["tasks"]["incident"]["risk"] = "confirmed_incident"
    assert decide(ts, f)["ordered"] == ["incident", "urgent", "finish"]

@pytest.mark.parametrize("kind", ["finish_small", "short_useful"])
def test_bounded_fast_streak_includes_both_kinds(kind):
    ts = [task("fast"), task("old"),
          dict(task("done1"), status="completed"), dict(task("done2"), status="completed")]
    f = facts([t["id"] for t in ts])
    f["tasks"]["fast"][kind] = True
    f["tasks"]["fast"]["started"] = True
    f["tasks"]["fast"]["ready_since"] = 200
    f["fast_completions"] = [
        {"task": id, "kind": kind, "source": "acceptance/receipt", "completed_at": at}
        for id, at in [("done1", 500), ("done2", 600)]]
    assert decide(ts, f)["ordered"][0] == "old"
    assert decide(ts, f)["reason"] == "aging_after_fast_streak"

@pytest.mark.parametrize("field,value", [
    ("risk", None), ("capacity", None), ("permission", None), ("hold", True)])
def test_missing_admission_facts_cannot_launch(field, value):
    f = facts(["a"]); f["tasks"]["a"][field] = value
    assert decide([task("a")], f)["selected"] is None
    assert "a" in decide([task("a")], f)["blocked"]

def test_blocked_never_aged_into_launch_without_resolved_proof():
    t = dict(task("a"), status="blocked")
    f = facts(["a"]); f["tasks"]["a"]["status"] = "blocked"
    assert decide([t], f)["selected"] is None
    f["tasks"]["a"]["blocker_resolved"] = True
    assert decide([t], f)["selected"] == "a"

def test_unmet_native_dependency_beats_projection():
    ts = [dict(task("a"), deps='["b"]'), task("b")]
    f = facts(["a","b"]); f["tasks"]["a"].update(finish_small=True, started=True)
    assert decide(ts, f)["selected"] == "b"

@pytest.mark.parametrize("risk,reason", [
    ("ordinary", "keep_active"), ("confirmed_incident", "safe_handoff_required")])
def test_active_work_never_preempted(risk, reason):
    ts = [dict(task("active"), status="dispatched"), task("arrival")]
    f = facts(["active", "arrival"]); f["tasks"]["active"]["status"] = "dispatched"
    f["tasks"]["arrival"]["risk"] = risk
    d = decide(ts, f)
    assert d["selected"] is None and d["reason"] == reason
    assert d["active"] == ["active"]

@pytest.mark.parametrize("mutation", ["stale", "future", "run", "status", "missing", "duplicate"])
def test_missing_or_mismatched_facts_fail_closed(mutation):
    ts = [task("a")]; f = facts(["a"])
    if mutation == "stale": f["observed_at"] = NOW - 61
    if mutation == "future": f["observed_at"] = NOW + 1
    if mutation == "run": f["run_id"] = "other"
    if mutation == "status": f["tasks"]["a"]["status"] = "blocked"
    if mutation == "missing": f["tasks"].pop("a")
    if mutation == "duplicate": ts.append(task("a"))
    with pytest.raises(queue_rank.FactsError): decide(ts, f)

def test_read_only_and_stable_ties():
    ts = [task("b"), task("a")]; f = facts(["b","a"])
    before = deepcopy((ts,f))
    assert decide(ts,f)["ordered"] == ["b","a"]
    assert (ts,f) == before


@pytest.mark.parametrize("field,value", [
    ("risk", []), ("unblocks_started", [{}]), ("priority", []),
    ("ready_since", float("nan")), ("deadline", float("inf"))])
def test_malformed_projection_is_rejected_without_launch(field, value):
    f = facts(["a"]); f["tasks"]["a"][field] = value
    with pytest.raises(queue_rank.FactsError):
        decide([task("a")], f)

def test_native_completed_and_cancelled_never_return():
    ts = [dict(task("a"), status="completed"), dict(task("b"), status="cancelled")]
    d = decide(ts, facts(["a","b"]))
    assert d["selected"] is None and d["ordered"] == []
    assert d["closed"] == ["a","b"]


def test_unblocks_started_requires_native_dependency_edges():
    ts = [task("a"), task("b"), task("c")]
    f = facts(["a","b","c"])
    f["tasks"]["a"]["unblocks_started"] = ["b","c"]
    f["tasks"]["b"]["started"] = f["tasks"]["c"]["started"] = True
    with pytest.raises(queue_rank.FactsError, match="dependency projection"):
        decide(ts, f)

def test_native_unblock_multiple_started_precedes_quick():
    ts = [task("quick"), task("a"), dict(task("b"), deps='["a"]'),
          dict(task("c"), deps='["a"]')]
    f = facts(["quick","a","b","c"])
    f["tasks"]["quick"]["short_useful"] = True
    f["tasks"]["a"]["unblocks_started"] = ["b","c"]
    f["tasks"]["b"]["started"] = f["tasks"]["c"]["started"] = True
    d = decide(ts, f)
    assert d["ordered"] == ["a","quick"]
    assert set(d["blocked"]) == {"b","c"}


@pytest.mark.parametrize("result", ["cancelled", "canceled", " cancelled "])
def test_native_failed_cancelled_result_never_reopens(result):
    t = dict(task("a"), status="failed", result=result)
    f = facts(["a"]); f["tasks"]["a"].update(status="failed", blocker_resolved=True)
    d = decide([t], f)
    assert d["selected"] is None and d["closed"] == ["a"]


def test_cancelled_cannot_supply_unblocking_or_fast_evidence():
    ts = [task("a"), dict(task("b"), status="failed", result="cancelled", deps='["a"]')]
    f = facts(["a","b"]); f["tasks"]["b"].update(status="failed", started=True)
    f["tasks"]["a"]["unblocks_started"] = ["b"]
    with pytest.raises(queue_rank.FactsError, match="dependency projection"): decide(ts,f)
    f["tasks"]["a"]["unblocks_started"] = []
    f["fast_completions"] = [{"task":"b","kind":"finish_small","source":"receipt","completed_at":900}]
    with pytest.raises(queue_rank.FactsError, match="unproved fast completion"): decide(ts,f)


@pytest.mark.parametrize("field", ["observed_at", "deadline", "ready_since", "completed_at"])
@pytest.mark.parametrize("sign", [1, -1])
def test_oversized_json_integer_is_invalid_facts(field, sign):
    import json
    huge = json.loads(str(sign * 10**400))
    ts = [task("a")]
    f = facts(["a"])
    if field == "observed_at":
        f[field] = huge
    elif field == "completed_at":
        ts.append(dict(task("done"), status="completed"))
        f["fast_completions"] = [{"task": "done", "kind": "short_useful",
                                 "source": "receipt", "completed_at": huge}]
    else:
        f["tasks"]["a"][field] = huge
    with pytest.raises(queue_rank.FactsError):
        decide(ts, f)
