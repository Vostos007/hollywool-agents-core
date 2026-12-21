"""Реестр ролей Jev (roles.yaml): единая точка вызова и журнал jev_fallback."""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from pathlib import Path

import yaml

from . import client

ROLES_PATH = Path(__file__).with_name("roles.yaml")
FALLBACK_BASENAME = "jev_fallback.jsonl"

IN_REPO_HTTP_ROLES = frozenset({
    "dispatch_worker",
    "dispatch_reviewer",
    "diff_screen",
    "verdict_screen",
    "review_depth",
    "guard",
    "skill_route",
    "self_check",
    "night",
    "doc_stale",
    "catalog",
    "text_standard_eval",
    "negative_keywords",
    "session_triage",
})


class RoleNotRegistered(RuntimeError):
    """Роль не описана в roles.yaml — вызов Jev запрещён (сторож jev-fit)."""


class JevRoleUnavailable(client.JevUnavailable):
    """Jev недоступен: правило on_unavailable уже записано в журнал."""

    def __init__(self, role_id: str, rule: str, reason: str):
        super().__init__(reason)
        self.role_id = role_id
        self.rule = rule


def load_roles() -> dict:
    with ROLES_PATH.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    roles = data.get("roles") or {}
    if not isinstance(roles, dict):
        raise RuntimeError("roles.yaml: блок roles должен быть объектом")
    return roles


def role_config(role_id: str) -> dict:
    roles = load_roles()
    if role_id not in roles:
        raise RoleNotRegistered(role_id)
    cfg = roles[role_id]
    if not isinstance(cfg, dict):
        raise RuntimeError(f"roles.yaml: роль {role_id} — не объект")
    return cfg


def _fallback_log_path() -> str | None:
    explicit = os.environ.get("JEV_FALLBACK_LOG")
    if explicit:
        return explicit
    cost = os.environ.get("JEV_COST_LOG")
    if cost:
        return str(Path(cost).with_name(FALLBACK_BASENAME))
    return None


def log_fallback(role_id: str, reason: str) -> None:
    """JSONL jev_fallback + обязательная строка в stderr (не молчать)."""
    row = {
        "event": "jev_fallback",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "role": role_id,
        "reason": reason,
        "task": os.environ.get("JEV_TASK", ""),
    }
    line = json.dumps(row, ensure_ascii=False)
    print(f"jev_fallback: {line}", file=sys.stderr)
    path = _fallback_log_path()
    if not path:
        return
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as err:
        print(f"jev_fallback: не удалось записать {path}: {err}", file=sys.stderr)


def fallback_rule(exc: Exception, role_id: str) -> str:
    if isinstance(exc, JevRoleUnavailable):
        if exc.role_id != role_id:
            raise exc
        return exc.rule
    log_fallback(role_id, str(exc))
    return role_config(role_id)["on_unavailable"]


def ask(role_id: str, state, questions, *, backend=None, model=None, timeout=20):
    """Роль из реестра → backend_ask; сбой → JevRoleUnavailable (правило в exc)."""
    cfg = role_config(role_id)
    if role_id in IN_REPO_HTTP_ROLES and cfg.get("hollywool_agents_code") is False:
        raise RoleNotRegistered(role_id)
    key_env = cfg.get("api_key_env")
    qtype = cfg.get("question_type")
    if qtype and role_id != "catalog":
        if not any(
            isinstance(q, dict) and q.get("type") == qtype for q in questions.values()
        ):
            raise RuntimeError(
                f"roles.yaml/{role_id}: нет вопроса типа {qtype}")
    model = model or client.DEFAULT_MODEL
    api_provider = "typesafe" if cfg.get("endpoint", "typesafe") == "typesafe" else None
    ctx: dict = {"kind": role_id}
    if role_id == "session_triage":
        # A pilot reservation covers at most the three explicit HTTP attempts.
        # Redirects must not replay its POST or forward approved state elsewhere.
        ctx["allow_redirects"] = False
    if api_provider is not None:
        ctx["api_provider"] = api_provider
    if key_env:
        ctx["key_env"] = key_env
    extra = {}
    if (backend or os.environ.get("JEV_BACKEND", "real")) == "subscription":
        extra["subscription_config"] = role_config("catalog_judge")
    try:
        with client.ask_context(**ctx):
            return client.backend_ask(
                state, questions, backend=backend, model=model, timeout=timeout, **extra
            )
    except client.JevUnavailable as exc:
        rule = cfg.get("on_unavailable", "")
        log_fallback(role_id, str(exc))
        wrapped = JevRoleUnavailable(role_id, rule, str(exc))
        wrapped.usage = getattr(exc, "usage", {})
        raise wrapped from exc


def cost_rows(log_path: Path) -> list[dict]:
    if not log_path.is_file():
        return []
    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def summarize_latency(log_path: Path, fallback_path: Path | None = None) -> dict:
    """p50/p95 задержки (ms) и доля фолбэка по ролям; пустой лог → {}."""
    by_role: dict[str, list[float]] = {}
    for row in cost_rows(log_path):
        role = row.get("kind") or "(без роли)"
        try:
            ms = float(row.get("latency_ms"))
        except (TypeError, ValueError):
            continue
        by_role.setdefault(role, []).append(ms)
    fallback_counts: dict[str, int] = {}
    fb_path = fallback_path
    if fb_path is None and log_path.is_file():
        fb_path = log_path.with_name(FALLBACK_BASENAME)
    if fb_path and fb_path.is_file():
        for row in cost_rows(fb_path):
            if row.get("event") != "jev_fallback":
                continue
            role = row.get("role") or "(без роли)"
            fallback_counts[role] = fallback_counts.get(role, 0) + 1
    out: dict[str, dict] = {}
    for role, samples in sorted(by_role.items()):
        samples_sorted = sorted(samples)
        n = len(samples_sorted)
        p50 = statistics.median(samples_sorted)
        p95_idx = max(0, min(n - 1, math.ceil(0.95 * n) - 1))
        p95 = samples_sorted[p95_idx]
        fb = fallback_counts.get(role, 0)
        attempts = n + fb
        out[role] = {
            "requests": n,
            "fallbacks": fb,
            "fallback_share": round(fb / attempts, 4) if attempts else 0.0,
            "p50_ms": round(p50, 3),
            "p95_ms": round(p95, 3),
        }
    for role, fb in fallback_counts.items():
        if role not in out:
            out[role] = {
                "requests": 0,
                "fallbacks": fb,
                "fallback_share": 1.0 if fb else 0.0,
                "p50_ms": 0.0,
                "p95_ms": 0.0,
            }
    return out


def summarize_costs(log_path: Path, fallback_path: Path | None = None) -> dict:
    """Сумма cost_usd по ролям (дополнение к summarize_latency)."""
    by_role: dict[str, list[float]] = {}
    for row in cost_rows(log_path):
        role = row.get("kind") or "(без роли)"
        try:
            cost = float(row.get("cost") or 0.0)
        except (TypeError, ValueError):
            cost = 0.0
        by_role.setdefault(role, []).append(cost)
    out: dict[str, dict] = {}
    for role, costs in sorted(by_role.items()):
        out[role] = {"cost_sum_usd": round(sum(costs), 6), "requests": len(costs)}
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roles-json", action="store_true", help="вывести реестр ролей JSON")
    parser.add_argument("--cost-log", type=Path, help="путь JEV_COST_LOG (JSONL)")
    parser.add_argument("--json", action="store_true", help="сводка JSON")
    args = parser.parse_args(argv)
    if args.roles_json:
        print(json.dumps(load_roles(), ensure_ascii=False, indent=2))
        return 0
    log = args.cost_log or os.environ.get("JEV_COST_LOG")
    if not log:
        print("registry: укажите --cost-log или JEV_COST_LOG", file=sys.stderr)
        return 1
    latency = summarize_latency(Path(log))
    if args.json:
        print(json.dumps({"latency": latency, "cost": summarize_costs(Path(log))},
                         ensure_ascii=False, indent=2))
        return 0 if latency else 1
    if not latency:
        print(f"нет данных задержки (latency_ms): {log}", file=sys.stderr)
        return 1
    print("role\trequests\tfallbacks\tfallback_share\tp50_ms\tp95_ms")
    for role, row in latency.items():
        print(f"{role}\t{row['requests']}\t{row['fallbacks']}\t{row['fallback_share']:.4f}"
              f"\t{row['p50_ms']}\t{row['p95_ms']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
