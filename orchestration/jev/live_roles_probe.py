#!/usr/bin/env python3
"""Три замера через точки входа окружения (jev-fit п.2, COORDINATOR-NOTE).

1) skill_route_hook.py — JSON на stdin, как Claude Code UserPromptSubmit.
2) argv night_worker_entry.NIGHT_JEV_ARGV — срез ExecStart ночного воркера.
3) dispatch --admit — тот же путь, что lane up до Jev (admit_keyed).

Модель и endpoint — только из свежей строки JEV_COST_LOG (probe_id), actual_model.
"""
import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from orchestration.jev import client
from orchestration.jev.night_worker_entry import NIGHT_JEV_ARGV

REPO = Path(__file__).resolve().parents[2]
HOOK_SCRIPT = REPO / "orchestration" / "jev" / "skill_route_hook.py"
KEY_PREFIX = [
    "hw-secrets", "run", "--project", "shared-services", "--env", "prod",
    "--path", "/jev", "--",
]


def _redact(text: str) -> str:
    for token in ("PI_TYPESAFE_API_KEY", "OPENROUTER_API_KEY", "Bearer "):
        text = text.replace(token, "[REDACTED]")
    return text


def _fresh_cost_row(cost_log: Path, probe_id: str, kind: str) -> dict:
    if not cost_log.is_file():
        return {}
    try:
        lines = cost_log.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("probe_id") != probe_id or row.get("kind") != kind:
            continue
        return row
    return {}


def _enrich_from_cost(row: dict, cost_log: Path, probe_id: str, kind: str) -> None:
    usage = _fresh_cost_row(cost_log, probe_id, kind)
    model = usage.get("actual_model")
    if isinstance(model, str) and model:
        row["model"] = model
    if usage.get("latency_ms") is not None:
        row["latency_ms"] = usage["latency_ms"]
    row["endpoint"] = client.TYPESAFE_URL if usage else row.get("endpoint")


def _run(cmd: list, *, env, cwd, stdin=None, timeout=180) -> subprocess.CompletedProcess:
    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd, cwd=cwd, env=env, input=stdin, capture_output=True, text=True,
        timeout=timeout, check=False,
    )
    proc.elapsed_s = round(time.perf_counter() - t0, 3)  # type: ignore[attr-defined]
    return proc


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    probe_id = uuid.uuid4().hex[:12]
    cost_log = args.out.with_suffix(".cost.jsonl")
    cost_log.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO),
        "JEV_BACKEND": "real",
        "JEV_COST_LOG": str(cost_log),
        "JEV_FALLBACK_LOG": str(cost_log.with_name("jev_fallback.jsonl")),
        "JEV_PROBE_ID": probe_id,
    }
    rows = []
    prompt = (
        "Нужно починить orchestration lane relay: проверь skill pytest orchestration "
        "и предложи маршрут скилла для рефакторинга dispatch admit"
    )

    hook_stdin = json.dumps({"prompt": prompt, "cwd": str(REPO)}, ensure_ascii=False)
    hook_cmd = [*KEY_PREFIX, sys.executable, str(HOOK_SCRIPT)]
    proc = _run(hook_cmd, env=env, cwd=REPO, stdin=hook_stdin + "\n")
    hook_row = {
        "context": "claude_hook_skill_route",
        "entry": str(HOOK_SCRIPT.relative_to(REPO)),
        "argv": [str(HOOK_SCRIPT.name)],
        "rc": proc.returncode,
        "seconds": proc.elapsed_s,  # type: ignore[attr-defined]
        "endpoint": None,
        "model": None,
        "latency_ms": None,
        "degraded": proc.returncode != 0,
        "snippet": _redact((proc.stdout or "")[:500]),
    }
    _enrich_from_cost(hook_row, cost_log, probe_id, "skill_route")
    rows.append(hook_row)

    night_line = "docs/backlog/night-safe.md | чинить опечатку в docstring без денег"
    night_cmd = [*KEY_PREFIX, sys.executable, *NIGHT_JEV_ARGV]
    proc = _run(night_cmd, env={**env, "JEV_TASK": "systemd-night-probe"},
                cwd=REPO, stdin=night_line + "\n")
    night_row = {
        "context": "systemd_night_worker",
        "entry": "orchestration/jev/night_worker_entry.NIGHT_JEV_ARGV",
        "argv": NIGHT_JEV_ARGV,
        "rc": proc.returncode,
        "seconds": proc.elapsed_s,  # type: ignore[attr-defined]
        "endpoint": None,
        "model": None,
        "latency_ms": None,
        "degraded": True,
        "snippet": _redact((proc.stdout or "")[:500]),
    }
    try:
        verdicts = json.loads(proc.stdout or "[]")
        if isinstance(verdicts, list) and verdicts:
            night_row["degraded"] = any(v.get("degraded") for v in verdicts)
    except json.JSONDecodeError:
        pass
    _enrich_from_cost(night_row, cost_log, probe_id, "night")
    rows.append(night_row)

    brief = REPO / ".agent" / "artifacts" / "example_task" / "НАРЯД.md"
    admit_argv = [
        "-m", "orchestration.jev.dispatch", "--admit", str(brief),
        "--worker", "auto", "--project", str(REPO), "--lane", "jev-fit",
        "--run", "live-probe", "--coordinator", "probe", "--json",
    ]
    proc = _run([*KEY_PREFIX, sys.executable, *admit_argv],
                env={**env, "JEV_TASK": "jev-fit-panel", "AGENTS_HOME": str(REPO)},
                cwd=REPO)
    lane_row = {
        "context": "lane_up_dispatch_admit",
        "entry": "orchestration.jev.dispatch.admit_keyed",
        "argv": admit_argv,
        "rc": proc.returncode,
        "seconds": proc.elapsed_s,  # type: ignore[attr-defined]
        "endpoint": None,
        "model": None,
        "latency_ms": None,
        "degraded": proc.returncode != 0,
        "snippet": _redact((proc.stdout or "")[:500]),
    }
    try:
        decision = json.loads(proc.stdout or "{}")
        if isinstance(decision, dict):
            lane_row["degraded"] = bool(decision.get("degraded"))
    except json.JSONDecodeError:
        lane_row["degraded"] = True
    _enrich_from_cost(lane_row, cost_log, probe_id, "dispatch_worker")
    rows.append(lane_row)

    text = json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    print(text, end="")
    ok = all(
        r.get("rc") == 0
        and r.get("model")
        and r.get("endpoint") == client.TYPESAFE_URL
        and r.get("degraded") is False
        for r in rows
    )
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
