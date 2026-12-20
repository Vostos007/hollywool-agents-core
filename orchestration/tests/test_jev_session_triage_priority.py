"""Offline-only tests for the deterministic P0-P4 host mapping (spec:
.agent/artifacts/PRIORITY_SPEC_P0-P4.md). Pure functions, no network, no
client/registry, no keys. Eight scenarios from the owner's addendum."""
import math

from orchestration.jev import session_triage_priority as prio
from orchestration.jev.session_triage_priority import Facts, evaluate

NOW = 1_800_000_000.0


def test_conflict_far_deadline_vs_verified_severity_stays_p0_not_averaged_down():
    # Severity wins over a far deadline; a low advisory score never lowers
    # a verified P0 (no averaging an incident into routine urgency).
    f = Facts(evidence_id="EV-1", evidence_time=NOW, harm_confirmed=True,
              deadline_verified=True, deadline=NOW + 86_400, deadline_imminent=False,
              newfact=True)
    for score in (0.0, 1.5, 3.0):
        v = evaluate(f, "progress", score)
        assert (v.priority, v.action_type) == ("P0", "escalate"), (score, v)
        assert v.rule == prio.RULE_P0_VERIFIED and v.ping is True
    # Same class without any deadline fact at all.
    v = evaluate(Facts(evidence_id="EV-1", evidence_time=NOW, purchase_blocked=True,
                       newfact=True), "blocked", 2.0)
    assert v.priority == "P0" and v.rule == prio.RULE_P0_VERIFIED


def test_old_repeated_wait_without_newfact_never_pings():
    # Long aging with no new verified fact: no ping, no class raise; age only
    # moves the in-class rank, never the class (no starvation escalation).
    old = Facts(age=7200.0, newfact=False)
    v = evaluate(old, "waiting", 3.0)
    assert (v.priority, v.action_type) == ("P3", "wait")
    assert v.ping is False and "+no_newfact_no_ping" in v.rule
    # Same facts with a newfact: still P3 (aging alone raises nothing),
    # but ranks earlier inside the class than a fresh wait.
    v_new = evaluate(Facts(age=7200.0, newfact=True), "waiting", 3.0)
    fresh = evaluate(Facts(age=0.0, newfact=True), "waiting", 3.0)
    assert v_new.priority == "P3" and fresh.priority == "P3"
    assert v_new.rank < fresh.rank


def test_healthy_running_is_p4_and_not_pinged_even_at_score_3():
    f = Facts(healthy_running=True, newfact=True)
    v = evaluate(f, "progress", 3.0)
    assert (v.priority, v.action_type) == ("P4", "wait")
    assert v.rule == prio.RULE_HEALTHY_RUNNING and v.ping is False
    # Dedup by stable task: even a "new" fact about healthy work stays quiet.
    assert evaluate(Facts(healthy_running=True, newfact=True, age=0.0),
                    "progress", 2.0).ping is False


def test_silence_or_stale_is_unknown_p4_not_stalled():
    for f in (Facts(silent_or_stale=True, newfact=True),
              Facts(silent_or_stale=True, newfact=True, age=9_000.0)):
        v = evaluate(f, "unknown", 0.0)
        assert (v.priority, v.action_type) == ("P4", "wait")
        # The verdict claims silence/unknown, never a stalled/failed status.
        assert v.rule == prio.RULE_SILENCE_UNKNOWN
        assert v.ping is False


def test_imminent_verified_deadline_is_p1_escalate():
    f = Facts(evidence_id="EV-2", evidence_time=NOW, deadline_verified=True,
              deadline=NOW + 600, deadline_imminent=True, newfact=True)
    v = evaluate(f, "waiting", 1.0)
    assert (v.priority, v.action_type, v.rule) == ("P1", "escalate", prio.RULE_P1_VERIFIED)
    assert v.ping is True
    # An unverified imminent deadline is not P1: it falls through to default.
    v2 = evaluate(Facts(deadline_verified=True, deadline=NOW + 600,
                        deadline_imminent=True, newfact=True), "waiting", 3.0)
    assert v2.priority == "P3"
    # A verified concrete question unlocking several dependents is P1 respond.
    v3 = evaluate(Facts(evidence_id="EV-3", evidence_time=NOW, dependent_tasks=2,
                        newfact=True), "needs_review", 1.0)
    assert (v3.priority, v3.action_type) == ("P1", "respond")


def test_ready_fix_outranks_cosmetic_and_default():
    ready = evaluate(Facts(ready_artifact=True, newfact=True), "progress", 2.0)
    cosmetic = evaluate(Facts(newfact=True), "progress", 0.0)
    assert (ready.priority, ready.action_type) == ("P2", "review")
    assert cosmetic.priority == "P3" and cosmetic.rule == prio.RULE_DEFAULT
    assert prio.CLASSES.index(ready.priority) < prio.CLASSES.index(cosmetic.priority)
    # In-class order: nearer verified deadline first, then more dependents.
    a = evaluate(Facts(ready_artifact=True, newfact=True, deadline_verified=True,
                       deadline=NOW + 60), "progress", 1.0)
    b = evaluate(Facts(ready_artifact=True, newfact=True, deadline_verified=True,
                       deadline=NOW + 600), "progress", 3.0)
    assert a.rank < b.rank and a.priority == b.priority == "P2"


def test_uncertain_critical_capped_to_p2_check():
    # Claimed harm without auditable evidence is never P0/P1, whatever the
    # advisory score: urgent verification instead of escalation.
    for score in (0.0, 3.0):
        v = evaluate(Facts(harm_confirmed=True, newfact=True), "blocked", score)
        assert (v.priority, v.action_type) == ("P2", "check"), (score, v)
        assert v.rule == prio.RULE_UNVERIFIED_HIGH_RISK
    v = evaluate(Facts(purchase_blocked=True, newfact=True, evidence_id="EV-4"),
                 "blocked", 3.0)  # id without time is not auditable evidence
    assert (v.priority, v.action_type, v.rule) == ("P2", "check", prio.RULE_UNVERIFIED_HIGH_RISK)


def test_owner_conflict_checks_owner_once_no_second():
    f = Facts(evidence_id="EV-5", evidence_time=NOW, harm_confirmed=True,
              owner_conflict=True, newfact=True)
    v = evaluate(f, "blocked", 3.0)
    assert v.action_type == "check" and v.ping is False
    assert v.rule == prio.RULE_OWNER_CONFLICT
    assert v.priority == "P0"  # the verified fact stays true underneath
    # Fails closed on malformed advisory inputs: no silent defaults.
    for bad_cat, bad_score in (("execute", 1.0), ("waiting", 3.5), ("waiting", float("nan")),
                               ("waiting", "2")):
        try:
            evaluate(Facts(newfact=True), bad_cat, bad_score)
        except (ValueError, TypeError):
            pass
        else:  # pragma: no cover - explicit failure with the offending pair
            raise AssertionError((bad_cat, bad_score))
