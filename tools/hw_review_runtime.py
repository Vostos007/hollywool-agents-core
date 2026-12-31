#!/usr/bin/env python3
"""Private hw-review CLI adapter for the existing hw-run confinement and job reader."""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().with_name("hw-run")))
import hw_run  # noqa: E402


def codex(job: Path, argv: list[str]) -> int:
    repo = Path.cwd().resolve()
    home = Path.home().resolve()
    # Ignore caller/project PATH. Installed tools and their interpreters are the only candidates.
    paths = [home / ".local" / "bin", Path("/usr/local/bin"), Path("/usr/bin"), Path("/bin")]
    path = os.pathsep.join(str(p) for p in paths if not p.resolve().is_relative_to(repo))
    os.environ["PATH"] = path
    binary = shutil.which("codex", path=path)
    if not binary or Path(binary).resolve().is_relative_to(repo):
        raise ValueError("Codex missing on the restricted PATH")
    if not (home / ".codex").is_dir():
        raise ValueError("Codex service state is not available for a private overlay")
    # User settings are disabled on argv. Do not execute candidate-provided native settings.
    config = repo / ".codex" / "config.toml"
    if config.exists() or config.is_symlink() or config.parent.is_symlink():
        raise ValueError("a project Codex config prevents proving restricted launch")
    prefix = hw_run.bwrap_prefix(hw_run.require_sandbox(), "codex", repo, job,
                                 {"PATH": path, "CODEX_HOME": str(home / ".codex")})
    # The caller reads the isolated journal, then removes the task-owned overlay.
    return subprocess.run([*prefix, binary, *argv[1:]], cwd=repo, env={}).returncode


def review_facts(job_id: str) -> dict:
    if not hw_run.SAFE_ID_RE.fullmatch(job_id) or not job_id.startswith("job-"):
        raise ValueError("invalid job id")
    job = hw_run.jobs_root().resolve() / job_id
    if job.resolve() != job:
        raise ValueError("job is not a private runner directory")
    request = hw_run.hw_scores._read_receipt_strict(job / "request.json", "request.json", job_id)
    result = hw_run.hw_scores._read_receipt_strict(job / "result.json", "result.json", job_id)
    if (result.get("job_id") != job_id or request.get("task_mode") != "review"
            or not isinstance(request.get("review_admission"), dict)
            or any(request.get(k) != result.get(k) for k in ("agent", "workdir", "resolved_model_id", "review_admission"))):
        raise ValueError("job request does not match the exact review result")
    return hw_run.confined_review_facts(result, job_dir=job)


def _uncommitted_at(directory: Path, job: str) -> int | None:
    """When a job that made no commit of its own finished (epoch seconds); None if it committed
    or its receipt does not say. Its work can only be in a commit made after that moment (#1256).
    The end is the runner's finished_at in status.json; started_at + elapsed_s counts the launch
    preparation twice and lands after the real end, so it stays only for records without the
    field (#1258)."""
    result = hw_run.hw_scores._read_receipt_strict(directory / "result.json", "result.json", job)
    try:  # an earlier attempt may have committed before the automatic retry; unreadable = not proven
        attempts = [hw_run.read_json(path) for path in directory.glob("attempt-*/result.json")]
        if any(item.get("head_start") != item.get("head_end") for item in [result, *attempts]):
            return None
    except (OSError, ValueError, RecursionError, AttributeError):
        return None
    try:
        status = hw_run.read_json(directory / "status.json")
    except (OSError, ValueError, RecursionError):
        status = {}
    finished = status.get("finished_at") if isinstance(status, dict) else None
    if type(finished) in (int, float) and math.isfinite(finished):
        return int(finished)
    times = [result.get("started_at"), result.get("elapsed_s")]
    if any(type(value) not in (int, float) for value in times):
        return None
    return int(sum(times))


def authors(jobs: list[str]) -> list[dict]:
    records = []
    registry = hw_run.model_registry()
    vendors = registry.vendor_families_by_model()
    supported = hw_run.hw_scores.review_author_vendors()
    for job in jobs:
        target = hw_run.hw_scores.review_target(job)
        directory = hw_run.jobs_root() / job
        # The canonical collector includes every attempt, switch and substitution; a planned
        # model is a conservative addition, never the only proof of an executed attempt.
        models = set(target["author_models"])
        observed = set()
        for attempt in [directory, *sorted(directory.glob("attempt*"))]:
            result = hw_run.hw_scores._read_receipt_strict(attempt / "result.json", "result.json", job)
            if result.get("status") == "failed" and result.get("reason") == "launch_error" and result.get("rc") is None:
                continue
            proof = result.get("runtime_proof") or {}
            native = proof.get("native_review") or {}
            observations = set()
            for names in (native.get("models", []), proof.get("observed_models", []),
                          [proof["observed_model"]] if proof.get("observed_model") is not None else []):
                if not isinstance(names, list) or any(not isinstance(m, str) or not m for m in names):
                    raise ValueError("native author model unavailable")
                observations.update(names)
            if not observations:
                raise ValueError("native author model unavailable")
            observed.update(observations)
        by_model = [registry.vendor_of_model(m, vendors) for m in models | observed]
        if not observed or any(not families or not families <= supported for families in by_model):
            raise ValueError("unrecognized author vendor family")
        families = set().union(*by_model)
        records.append({"job_id": job, "head_end": target["head_end"],
                        "uncommitted_at": _uncommitted_at(directory, job), "families": sorted(families),
                        "risks": hw_run.hw_scores.review_risk_gates(target["risks"])})
    return records


def main(args: list[str]) -> int:
    try:
        match args:
            case ["codex", job, "codex", *options]:
                return codex(Path(job), ["codex", *options])
            case ["authors", *jobs] if jobs:
                print(json.dumps(authors(jobs)))
                return 0
            case ["facts", job_id]:
                print(json.dumps(review_facts(job_id)))
                return 0
    except (OSError, hw_run.HwRunError, hw_run.hw_scores.ScoresError, ValueError,
            TypeError, AttributeError, KeyError, RecursionError, subprocess.SubprocessError) as exc:
        print(f"hw-review runtime unavailable ({type(exc).__name__})", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
