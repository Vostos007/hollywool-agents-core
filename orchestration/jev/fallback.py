"""Применение on_unavailable из roles.yaml (наряд jev-fit, п.4)."""
from __future__ import annotations

from . import client


def apply(role_id: str, exc: Exception, **context):
    from .registry import JevRoleUnavailable, fallback_rule, role_config

    rule = fallback_rule(exc, role_id)
    if role_config(role_id).get("on_unavailable") != rule:
        raise RuntimeError(f"роль {role_id}: правило {rule!r} не совпадает с реестром")

    if rule == "fail_open_no_block":
        return {
            "noul": None,
            "block": False,
            "reason": "jev недоступен",
            "degraded": True,
        }
    if rule == "keep_full_skill_list":
        from .skill_route import Route
        return Route([], True, f"jev недоступен: {exc}")
    if rule == "fail_open_sieve":
        return {}, {}, str(exc)
    if rule == "fail_closed_full_review" and role_id == "verdict_screen":
        from .verdict_screen import Verdict as VS
        return VS(degraded=True, reason=f"сито недоступно: {exc}")
    if rule == "fail_closed_full_review":
        raise client.JevUnavailable(str(exc))
    if rule == "fail_open_skip_check":
        from .self_check import Criterion
        criteria = context.get("criteria") or []
        return [Criterion(n, None, True, True) for n, _ in criteria]
    if rule == "fail_closed_unsafe":
        verdicts = context.get("verdicts") or []
        for verdict in verdicts:
            verdict.safe, verdict.degraded, verdict.noul = False, True, 0.0
        return verdicts, 0.0
    if rule == "fail_closed_no_verdicts":
        return [], context.get("not_candidate", 0), 0.0, True
    if rule == "hold_task":
        from .catalog import _hold_answer, _public_error
        task = context["task"]
        return _hold_answer(
            task["kind"], _public_error(exc), test_mode=context.get("backend") == "mock"
        )
    if rule == "skip_row":
        return None
    if rule in ("first_cheap_worker", "first_priority_reviewer"):
        from .dispatch import Verdict
        return Verdict(
            context["fallback"],
            {},
            context.get("excluded") or {},
            0.0,
            True,
            f"jev недоступен: {exc}",
            model_call=True,
        )
    raise client.JevUnavailable(
        f"нет обработчика фолбэка {role_id}/{rule}: {exc}"
    )
