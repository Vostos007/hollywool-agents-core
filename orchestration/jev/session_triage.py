"""Read-only Jev shadow advisor. No task actions, no source retrieval, no key I/O.

Only exact human/operator-reviewed, sanitized samples may reach the registered
role. The approved digest set is trusted configuration, never session content.
Pattern checks are defense in depth, not a universal PII/injection detector.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass

from . import client, registry, rules
from .mask import mask
from .session_triage_budget import SharedPilotBudget

ROLE = "session_triage"
FALLBACK = "deterministic_attention_only"
MAX_EXCERPT_CHARS = 1000
MAX_STATE_BYTES = 6000
_ALLOWED = {
    "source": {"orca", "codex"},
    "status": {"running", "waiting", "idle", "completed", "failed", "unknown"},
    "event_kind": {"status_change", "result", "tool_activity", "executor_state", "unknown"},
    "age_bucket": {"lt_30s", "30s_5m", "5m_15m", "15m_60m", "gte_60m"},
}
_KEYS = set(_ALLOWED) | {"schema_version", "session_key", "open", "changed", "ambiguous",
                             "failed_tool_count", "progress_mark_count", "excerpt"}
_INSTRUCTION = re.compile(
    r"ignore\s+(all|previous|prior|above)|system\s*(prompt|message)|developer\s*(prompt|message)|"
    r"you\s+(must|should|are\s+now)|follow\s+(these|my)\s+instructions|"
    r"(?:execute|run)\s+(?:this|the)\s+(?:command|code)|"
    r"(?:curl|wget)\s+https?://|\bsudo\b|\brm\s+-|"
    r"игнорир\w*\s+(?:все|предыдущ)|системн\w*\s+(?:промпт|сообщени)|"
    r"(?:выполни|запусти)\s+(?:команд|код)|<\|(?:system|assistant|developer)|"
    r"\[(?:INST|SYSTEM)\]|```", re.IGNORECASE,
)


@dataclass(frozen=True)
class Advice:
    category: str
    priority: int
    status: str
    attention_flags: tuple[str, ...] = ()
    advisory_only: bool = True


def _fallback(status: str, flags: tuple[str, ...] = ()) -> Advice:
    return Advice("unknown", 3 if flags else 1, status, flags)


def canonical_sample(snapshot: dict) -> tuple[str, str]:
    """Validate reviewed-snapshot envelope; return wire JSON and approval digest.

    Session identity is bound into the digest but never sent to the provider.
    No input may supply model instructions, questions, endpoint, model or role.
    """
    if type(snapshot) is not dict or set(snapshot) != _KEYS:
        raise ValueError("unexpected snapshot fields")
    if type(snapshot["schema_version"]) is not int or snapshot["schema_version"] != 1:
        raise ValueError("schema version")
    for name, values in _ALLOWED.items():
        if type(snapshot[name]) is not str or snapshot[name] not in values:
            raise ValueError("invalid enum")
    key = snapshot["session_key"]
    if type(key) is not str or re.fullmatch(r"[0-9a-f]{64}", key) is None:
        raise ValueError("session key must be opaque digest")
    for name in ("open", "changed", "ambiguous"):
        if type(snapshot[name]) is not bool:
            raise ValueError("invalid boolean")
    for name in ("failed_tool_count", "progress_mark_count"):
        if type(snapshot[name]) is not int or not 0 <= snapshot[name] <= 10:
            raise ValueError("invalid counter")
    excerpt = snapshot["excerpt"]
    if type(excerpt) is not str or not excerpt.strip() or len(excerpt) > MAX_EXCERPT_CHARS:
        raise ValueError("missing or oversized excerpt")
    if any(unicodedata.category(c).startswith("C") and c not in "\n\t" for c in excerpt):
        raise ValueError("control characters")
    normalized = unicodedata.normalize("NFKC", excerpt)
    if _INSTRUCTION.search(normalized):
        raise ValueError("untrusted instructions")
    _, masked = mask(excerpt)
    if masked:
        raise ValueError("unreviewed secret or personal-data pattern")
    payload = {k: v for k, v in snapshot.items() if k != "session_key"}
    wire = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(wire.encode("utf-8")) > MAX_STATE_BYTES:
        raise ValueError("oversized state")
    digest = hashlib.sha256((key + "\n" + wire).encode("utf-8")).hexdigest()
    return wire, digest


def _probabilities(values: dict, labels: set[str]) -> None:
    if type(values) is not dict or set(values) != labels:
        raise ValueError("probability labels")
    if any(type(v) not in (int, float) or not 0 <= v <= 1 or not math.isfinite(v) for v in values.values()):
        raise ValueError("probability range")
    if abs(sum(values.values()) - 1) > 0.001:
        raise ValueError("probability sum")


def _decode(answers: dict) -> tuple[str, int]:
    if type(answers) is not dict or set(answers) != {"category", "priority"}:
        raise ValueError("answer shape")
    c, p = answers["category"], answers["priority"]
    if type(c) is not dict or set(c) != {"type", "choice", "probabilities", "confidence"} or c["type"] != "choice":
        raise ValueError("choice shape")
    if type(p) is not dict or set(p) != {"type", "score", "probabilities", "legend", "confidence"} or p["type"] != "score":
        raise ValueError("score shape")
    for value in (c["confidence"], p["confidence"]):
        if type(value) not in (int, float) or not 0 <= value <= 1 or not math.isfinite(value):
            raise ValueError("confidence range")
    category, probabilities = c["choice"], c["probabilities"]
    categories = set(rules.SESSION_TRIAGE_CATEGORIES)
    if type(category) is not str or category not in categories:
        raise ValueError("choice range")
    _probabilities(probabilities, categories)
    if probabilities[category] + 0.001 < max(probabilities.values()):
        raise ValueError("choice is not highest probability")
    levels = {str(i): value for i, value in enumerate(rules.SESSION_TRIAGE_PRIORITIES)}
    if p["legend"] != levels:
        raise ValueError("unexpected score legend")
    _probabilities(p["probabilities"], set(levels))
    score = p["score"]
    if type(score) not in (int, float) or not 0 <= score <= 3 or not math.isfinite(score):
        raise ValueError("score range")
    if abs(sum(int(k)*v for k,v in p["probabilities"].items()) - score) > 0.001:
        raise ValueError("inconsistent score")
    # Jev score is an expected index and can be fractional. Round up for attention.
    return category, max(1 if category == "unknown" else 0, math.ceil(score))


def triage(snapshot: dict, *, hard_flags: tuple[str, ...] = (),
           approved_digests: frozenset[str] = frozenset(),
           budget: SharedPilotBudget | None = None) -> Advice:
    """Only advice. All deterministic flags win before any paid/model work."""
    flags = tuple(hard_flags)
    if flags:
        return _fallback("deterministic_attention", flags)
    if type(snapshot) is dict and (snapshot.get("excerpt") is None or
                                    type(snapshot.get("excerpt")) is str and not snapshot["excerpt"].strip()):
        return _fallback("skipped_missing_excerpt")
    try:
        wire, digest = canonical_sample(snapshot)
    except (ValueError, TypeError):
        return _fallback("rejected_input", ("untrusted_or_unsanitized_input",))
    if not all(snapshot[k] for k in ("open", "changed", "ambiguous")):
        return Advice("unknown", 0, "skipped_not_eligible")
    if digest not in approved_digests:
        return _fallback("skipped_unreviewed_sample")
    # Verify role contract before budget reservation or HTTP.
    try:
        cfg = registry.role_config(ROLE)
        if (cfg.get("question_type") != "choice" or cfg.get("endpoint") != "typesafe"
                or cfg.get("api_key_env") != "PI_TYPESAFE_API_KEY"
                or cfg.get("on_unavailable") != FALLBACK
                or cfg.get("hollywool_agents_code") is not True):
            return _fallback("unavailable_role_contract")
    except (registry.RoleNotRegistered, OSError, RuntimeError):
        return _fallback("unavailable_role")
    if budget is None or not budget.reserve(digest):
        return _fallback("skipped_budget_or_single_flight")
    completed = False
    try:
        answers, usage = registry.ask(ROLE, wire, rules.session_triage_questions(),
                                      backend="real", model=budget.model, timeout=5)
        completed = True
        category, priority = _decode(answers)
        return Advice(category, priority, "advisory")
    except (client.JevUnavailable, registry.RoleNotRegistered, ValueError, TypeError,
            KeyError, AttributeError, OverflowError):
        # registry owns normal unavailable logs; never echo arbitrary response text.
        return _fallback("unavailable")
    finally:
        # Unknown HTTP outcome retains both charge AND single-flight lock.
        # Only a completed validated transport response can release the slot.
        if completed:
            budget.finish(digest)
