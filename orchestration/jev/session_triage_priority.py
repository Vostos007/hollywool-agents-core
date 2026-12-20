"""Deterministic host-side triage classes P0-P4 for session_triage.

Maps verified local facts plus the advisory Jev Choice/Score to one of five
fixed priority classes, an in-class queue rank, and a suggested action_type.
Jev is advisory only: a low score never averages down a verified incident,
and nothing is raised to P0/P1 without auditable evidence (id + time).
No network, no credentials, no sqlite; pure function of its inputs. The
final JSON (task/sessionID, reason with evidenceID/time, confidence, exact
next step, blocked_by, owner, age/deadline) is assembled by the host from
verified facts; this module only fixes the class, rank and action suggestion.
Execution and permissions stay with dot/policy.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .rules import SESSION_TRIAGE_CATEGORIES

CLASSES = ("P0", "P1", "P2", "P3", "P4")
ACTION_TYPES = ("check", "respond", "review", "deploy", "escalate", "wait")

# Rules, first match wins. Names are stable and quoted in tests/docs.
RULE_P0_VERIFIED = "p0_verified_harm_or_purchase_blocked"
RULE_UNVERIFIED_HIGH_RISK = "unverified_high_risk_check_not_escalate"
RULE_P1_VERIFIED = "p1_verified_outage_deadline_or_dependents"
RULE_READY_ARTIFACT = "ready_artifact_review"
RULE_BLOCKED_SAFE_STEP = "blocked_single_task_safe_step_check"
RULE_HEALTHY_RUNNING = "healthy_running_not_pinged"
RULE_SILENCE_UNKNOWN = "silence_or_stale_is_unknown_not_stalled"
RULE_OWNER_CONFLICT = "owner_conflict_check_owner_no_second"
RULE_DEFAULT = "normal_unfinished_work_wait"


@dataclass(frozen=True)
class Facts:
    """Verified local facts only. Booleans mean the host verified them."""
    evidence_id: str | None = None      # auditable evidence id, or None
    evidence_time: float | None = None  # epoch seconds of that evidence
    harm_confirmed: bool = False        # current harm: money/data/security
    purchase_blocked: bool = False      # cannot finish or pay a purchase
    client_outage: bool = False         # ongoing client-facing failure
    deadline: float | None = None       # nearest deadline, epoch seconds
    deadline_verified: bool = False
    deadline_imminent: bool = False     # host window decision, a fact here
    ready_artifact: bool = False        # done; review/merge/deploy/live-check left
    blocked_with_safe_step: bool = False  # one blocked task, safe next step known
    dependent_tasks: int = 0            # confirmed tasks one answer unlocks
    healthy_running: bool = False       # active work needing no intervention
    silent_or_stale: bool = False       # no heartbeat, or stale snapshot
    owner_conflict: bool = False        # contradictory owner instruction
    age: float | None = None            # seconds already waited on an answer
    newfact: bool = False               # a verified fact newer than last ping

    @property
    def evidence_verified(self) -> bool:
        return (type(self.evidence_id) is str and bool(self.evidence_id.strip())
                and type(self.evidence_time) in (int, float)
                and math.isfinite(self.evidence_time))


@dataclass(frozen=True)
class Verdict:
    priority: str      # one of CLASSES
    action_type: str   # one of ACTION_TYPES; a suggestion, never execution
    rule: str          # deterministic rule that fired
    ping: bool         # whether the host may notify this session at all
    rank: tuple        # in-class queue order; smaller runs first


def _rank(f: Facts, score: float) -> tuple:
    # Inside one class: nearest verified deadline, most confirmed dependents,
    # longest wait, safe step available, higher advisory urgency.
    dl = f.deadline if (f.deadline_verified and f.deadline is not None
                        and math.isfinite(f.deadline)) else math.inf
    age = f.age if (f.age is not None and math.isfinite(f.age)) else 0.0
    return (dl, -max(0, f.dependent_tasks), -max(0.0, age),
            0 if f.blocked_with_safe_step else 1, -max(0.0, min(3.0, score)))


def evaluate(facts: Facts, category: str, score: float) -> Verdict:
    """First-match deterministic mapping. Advisory score never changes class."""
    if category not in SESSION_TRIAGE_CATEGORIES:
        raise ValueError("unknown category")
    if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 3:
        raise ValueError("score out of range")
    f = facts
    if type(f) is not Facts:
        raise TypeError("facts must be Facts")

    # Aging alone never raises a class and never pings a quiet session.
    if not f.newfact:
        base = _base(f, score)
        return Verdict(base.priority, base.action_type, base.rule + "+no_newfact_no_ping",
                       False, base.rank)
    if f.owner_conflict:
        # Underlying class stays (facts are true), but the action is only a
        # check with the owner and no second execution is started.
        base = _base(f, score)
        return Verdict(base.priority, "check", RULE_OWNER_CONFLICT, False, base.rank)
    return _base(f, score)


def _base(f: Facts, score: float) -> Verdict:
    rank = _rank(f, score)
    if (f.harm_confirmed or f.purchase_blocked) and f.evidence_verified:
        return Verdict("P0", "escalate", RULE_P0_VERIFIED, True, rank)
    if f.harm_confirmed or f.purchase_blocked:
        # High risk at low certainty: urgent verification, not escalation.
        return Verdict("P2", "check", RULE_UNVERIFIED_HIGH_RISK, True, rank)
    if f.evidence_verified and (f.client_outage
                                or (f.deadline_verified and f.deadline_imminent)
                                or f.dependent_tasks >= 2):
        action = "respond" if f.dependent_tasks >= 2 and not f.client_outage else "escalate"
        return Verdict("P1", action, RULE_P1_VERIFIED, True, rank)
    if f.ready_artifact:
        return Verdict("P2", "review", RULE_READY_ARTIFACT, True, rank)
    if f.blocked_with_safe_step:
        return Verdict("P2", "check", RULE_BLOCKED_SAFE_STEP, True, rank)
    if f.healthy_running:
        return Verdict("P4", "wait", RULE_HEALTHY_RUNNING, False, rank)
    if f.silent_or_stale:
        return Verdict("P4", "wait", RULE_SILENCE_UNKNOWN, False, rank)
    return Verdict("P3", "wait", RULE_DEFAULT, False, rank)
