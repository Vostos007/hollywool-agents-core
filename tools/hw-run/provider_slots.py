"""Bound parallel work per provider account.

Count running jobs rather than pending starts. Resolve legacy requests without
a quota via the provider roster. Recheck capacity before each launch, including
retries that move to a different account. Record the new provider and quota in
the retry request. DEFAULT_CONCURRENT gives starting points, not guarantees.
Use HW_RUN_<ACCOUNT>_CONCURRENT with uppercase names and underscores for hyphens.
"""
from __future__ import annotations

import os
import re
import time
from contextlib import AbstractContextManager
from typing import Callable

DEFAULT_CONCURRENT: dict[str, int] = {
    "zcode": 4,
}
NO_QUOTA = "none"

# Строка ожидания слота в stderr: в начале ожидания и не чаще раза в минуту.
SLOT_REPORT_INTERVAL_S = 60.0

GLM_1302_SENIOR = "glm-5.4"
GLM_1302_DOWNGRADE_EFFORTS = frozenset({"high", "xhigh", "max"})
GLM_1302_DOWNGRADE_KINDS = frozenset({"feature", "refactor"})
RATE_LIMIT_1302_JUNIOR_HINT = "rate limit 1302: повтор с нарастающей паузой на той же модели"


def is_senior_1302(result: dict | str) -> bool:
    if isinstance(result, str):
        return result.split("/")[-1] == GLM_1302_SENIOR
    for key in ("resolved_model_id", "model_key"):
        val = result.get(key)
        if isinstance(val, str) and val.split("/")[-1] == GLM_1302_SENIOR:
            return True
    return False


def is_large_downgrade_1302(result: dict) -> bool:
    effort = result.get("effort")
    if effort in GLM_1302_DOWNGRADE_EFFORTS:
        return True
    if result.get("task_type") == "large":
        return True
    if result.get("work_kind") in GLM_1302_DOWNGRADE_KINDS:
        return True
    return False


def rate_limit_1302_replacement_plan(
    result: dict,
    *,
    roster_entry: Callable[[str], dict],
    resolve_plan: Callable[..., dict],
    error_cls: type[Exception],
    confirmed_only: bool = False,
    **kwargs,
) -> dict:
    """Build a lower-tier replacement after a provider capacity error.

    Preserve the original effort and its justification. Review tasks must use
    a reviewer-capable model even when a smaller worker model is available.
    """
    large = is_large_downgrade_1302(result)
    try:
        block = roster_entry(result["agent"]).get("hw_run") or {}
    except error_cls:
        raise error_cls("rate_limit 1302: нет шага вниз для этой связки") from None
    cli = block.get("cli")
    task_mode = result.get("mode")
    fast_ok = kwargs.get("fast_ok", False)
    effort = kwargs.get("effort")
    to_53 = large or task_mode == "review"
    if cli == "opencode2":
        target_agent = "glm-oc" if to_53 else "glm-flash-oc"
        target_model = "zai-coding-plan/glm-5.3" if to_53 else None
    elif cli == "pi":
        target_agent = "glm-pi" if to_53 else "glm-flash-pi"
        target_model = "glm-5.3" if to_53 else None
    else:
        raise error_cls("rate_limit 1302: нет шага вниз для этой связки")
    plan = resolve_plan(target_agent, target_model, effort, fast_ok=fast_ok, task_mode=task_mode,
                        effort_reason=kwargs.get("effort_reason"), proposed=kwargs.get("effort_proposed"),
                        confirmed_only=confirmed_only)
    plan.update(
        requested_model=result.get("requested_model"),
        substituted_from={"agent": result["agent"], "model": result["model_key"]},
        substitution_reason="rate_limit 1302",
    )
    return plan


def _env_limit(account: str) -> int | None:
    key = "HW_RUN_" + re.sub(r"[^A-Za-z0-9]+", "_", account).upper() + "_CONCURRENT"
    raw = os.environ.get(key)
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def account_key(quota: str | None, provider: str | None) -> str | None:
    """Ключ аккаунта (слота): квота аккаунта из roster, если задана и не «none»; иначе provider."""
    if isinstance(quota, str) and quota and quota != NO_QUOTA:
        return quota
    return provider if isinstance(provider, str) and provider else None


def limit_for(account: str | None) -> int | None:
    if not isinstance(account, str) or not account:
        return None
    env = _env_limit(account)
    if env is not None:
        return env
    return DEFAULT_CONCURRENT.get(account)


def request_account(
    request: dict, legacy_account: Callable[[str | None], str | None]
) -> str | None:
    """Ключ аккаунта задания по его request.json: quota (запись с этим полем), иначе provider,
    сопоставленный с квотой через roster (запись старого формата, до круга 3 #679)."""
    if "quota" in request:
        return account_key(request.get("quota"), request.get("provider"))
    return legacy_account(request.get("provider"))


def running_on_account(
    account: str | None,
    *,
    exclude_job: str | None,
    list_jobs: Callable[[], list],
    jobs_root: Callable[[], object],
    read_json: Callable[..., dict],
    legacy_account: Callable[[str | None], str | None],
) -> int:
    """Сколько идущих заданий на том же аккаунте. Ключ идущего задания — quota его request.json
    (записывается при старте); request.json старого формата без поля — provider, сопоставленный
    с квотой через roster (legacy_account)."""
    count = 0
    root = jobs_root()
    for entry in list_jobs():
        if entry.get("state") != "running" or entry.get("preparing"):
            continue
        job_id = entry.get("job_id")
        if not isinstance(job_id, str) or job_id == exclude_job:
            continue
        try:
            request = read_json(root / job_id / "request.json")
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(request, dict):
            continue
        if request_account(request, legacy_account) == account:
            count += 1
    return count


def wait_for_slot(
    account: str | None,
    job,
    job_id: str,
    slot_wait_s: float,
    *,
    cancelled: Callable[[], bool],
    sleep: Callable[[float], None],
    list_jobs: Callable[[], list],
    jobs_root: Callable[[], object],
    read_json: Callable[..., dict],
    write_json: Callable[..., None],
    legacy_account: Callable[[str | None], str | None],
    status_lock: Callable[[], AbstractContextManager],
    now: Callable[[], float] | None = None,
    log: Callable[[str], None] | None = None,
) -> dict:
    """Ждёт свободный слот аккаунта до slot_wait_s (срок ожидания слота; время старта
    программы — отдельный start_timeout_s — к нему не относится). Возвращает ok, waited_s,
    concurrent_at_start. Пока ждёт, log (если задан) получает строку в начале ожидания и
    не чаще раза в минуту: аккаунт, занято/предел, сколько жду, сколько осталось.

    Каждый счёт занятых слотов идёт после sleep (или до первого sleep) — вызывающий держит
    свой замок задач на время счёта, а sleep получает колбэк, который на время паузы этот
    замок отпускает и берёт снова: ждать под замком нельзя — счёт под замком, пауза без него.
    Запись ожидания в status.json идёт под замком задания (status_lock — тот же, под которым
    cancel_job пишет cancelled): чтение и запись нельзя разделить отменой, а поверх cancelled
    запись не ставится — возвращается cancelled, и агент не запускается."""
    limit = limit_for(account)
    if limit is None:
        return {"ok": True, "waited_s": 0.0, "concurrent_at_start": None}
    now = time.time if now is None else now
    began = now()
    deadline = began + float(slot_wait_s)
    waited = 0.0
    reported: float | None = None  # момент прошлой строки log: следующая — не раньше чем через минуту
    status_path = job / "status.json"
    while True:
        if cancelled():
            return {"ok": False, "reason": "cancelled", "waited_s": waited}
        busy = running_on_account(
            account, exclude_job=job_id, list_jobs=list_jobs, jobs_root=jobs_root, read_json=read_json,
            legacy_account=legacy_account,
        )
        if busy < limit:
            return {"ok": True, "waited_s": waited, "concurrent_at_start": busy,
                    "limit": limit, "account": account}
        remaining = deadline - now()
        if remaining <= 0:
            return {
                "ok": False,
                "reason": "provider_slot_timeout",
                "waited_s": waited,
                "concurrent_at_start": busy,
                "limit": limit,
                "account": account,
            }
        if log is not None and (reported is None or now() - reported >= SLOT_REPORT_INTERVAL_S):
            reported = now()
            log(f"hw-run: слот аккаунта {account} занят ({busy}/{limit}), "
                f"жду: прошло {round(waited)} с, осталось {round(remaining)} с")
        try:
            with status_lock():
                status = read_json(status_path)
                if isinstance(status, dict) and status.get("state") == "cancelled":
                    return {"ok": False, "reason": "cancelled", "waited_s": waited, "account": account}
                write_json(
                    status_path,
                    {
                        **status,
                        "provider_slot_wait": {
                            "account": account,
                            "limit": limit,
                            "running_on_account": busy,
                            "waited_s": round(waited, 3),
                        },
                    },
                )
        except (OSError, ValueError, TypeError):
            pass
        step = min(0.5, remaining)
        sleep(step)
        waited = max(waited + step, now() - began)  # по часам: пересчёт заданий и замок тоже время