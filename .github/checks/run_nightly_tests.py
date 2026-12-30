"""Ночной шардированный прогон полного набора тестов для .github/workflows/nightly.yml."""
from __future__ import annotations

import argparse
import os
import pathlib
import re
import signal
import stat
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "orchestration"))
import hw_permit

PARIS_TZ = ZoneInfo("Europe/Paris")
TEST_DIRS = (
    "install/tests", "orchestration/tests", "tests",
    "tools/tests", "tools/hw-run/tests", "tools/hw-run/m1_pilot/task/tests",
    "tools/memory/tests", "tools/scanner", "tools/repo-split/tests",
)


def in_night_window(now: datetime | None = None) -> bool:
    dt = now.astimezone(PARIS_TZ) if now is not None else datetime.now(PARIS_TZ)
    return dt.hour >= 23 or dt.hour < 7


HOST_CLASS_MARKER = pathlib.Path("/etc/hw-ci/host-class")


def _dedicated_hw_ci_allowed(marker: pathlib.Path | None = None) -> bool:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return False
    target = HOST_CLASS_MARKER if marker is None else marker
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o022) != 0:
                return False
            return "HW_CI_DAYTIME_FULL_ALLOWED=1" in fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return False


def window_enforced() -> bool:
    """Решение владельца 24.12.2026: окно [23:00, 07:00) действует только на своём сервере.
    На облачном раннере GitHub (HW_RUNNER_KIND ровно 'github-hosted') или на выделенном
    CI-хосте hw-ci (root-owned non-writable /etc/hw-ci/host-class) полный набор разрешён
    в любое время; пустое и любое иное значение окно не снимает.
    HW_NIGHTLY_FORCE_OWNER не меняется: отдельное разрешение владельца в обход окна."""
    if os.environ.get("HW_RUNNER_KIND") == "github-hosted":
        return False
    return not _dedicated_hw_ci_allowed()


# One shard may need to wait for its peer when other projects hold two
# slots. Keep both budgets inside the job timeout and the Paris window.
WAIT_SECONDS = 120 * 60
RUN_SECONDS = 90 * 60


def remaining_seconds() -> int:
    now = datetime.now(PARIS_TZ)
    end = now.replace(hour=7, minute=0, second=0, microsecond=0)
    if now.hour >= 23:
        end += timedelta(days=1)
    return int(end.timestamp() - now.timestamp())


def shard_files(shard_spec: str) -> list[str]:
    all_tests = [p for d in TEST_DIRS for p in sorted((ROOT / d).glob("test_*.py"))]
    if not shard_spec:
        return [str(p.relative_to(ROOT)) for p in all_tests]
    try:
        idx_s, total_s = shard_spec.split("/", 1)
        idx, total = int(idx_s), int(total_s)
        assert 1 <= idx <= total
    except Exception as exc:
        raise ValueError(f"неверный формат --shard {shard_spec!r}, ожидается IDX/TOTAL (напр. 1/2)") from exc
    return [str(p.relative_to(ROOT)) for i, p in enumerate(all_tests) if (i % total) == (idx - 1)]


def checkpoint(path):
    """Only transport complete opaque records. A failed test vetoes automatic recovery."""
    if not path or path.is_symlink() or not path.is_file() or path.stat().st_size > 8 * 1024**2:
        return None
    lines = path.read_bytes().split(b"\n")[:-1]
    if len(lines) < 2 or not re.fullmatch(rb"[0-9a-f]{64}", lines[0]):
        return None
    if not all(re.fullmatch(rb"[0-9a-f]{64} [0-9a-f]{64}", line) for line in lines[1:]):
        return None
    return b"\n".join(lines) + b"\n"


def export_progress(progress, prior):
    try:
        if data := checkpoint(prior):
            with (progress / "progress.txt").open("xb") as out:
                out.write(data)
            print(f"Saved {len(data.splitlines()) - 1} complete results for a rerun of this shard.")
    except OSError as exc:
        print(f"::warning::Could not export progress ({type(exc).__name__}).", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ночной полный прогон тестов с шардированием.")
    ap.add_argument("--shard", default="", help="Шард вида IDX/TOTAL (напр. 1/2).")
    ap.add_argument("--progress-dir", type=pathlib.Path)
    args = ap.parse_args(argv)

    try:
        targets = shard_files(args.shard)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if not targets:
        print(f"шард {args.shard}: тестовых файлов нет")
        return 0

    if os.environ.get("HW_NIGHTLY_FORCE_OWNER") != "1" and not in_night_window() and window_enforced():
        now_s = datetime.now(PARIS_TZ).strftime("%H:%M")
        print(f"Остановлено перед стартом pytest: {now_s} Europe/Paris вне ночного окна [23:00, 07:00)", file=sys.stderr)
        return 1

    if os.environ.get("GITHUB_WORKFLOW_REF") == "Vostos007/hollywool-agents/.github/workflows/nightly.yml@refs/heads/main":
        import public_memory
        targets = public_memory.remaining(ROOT, targets)

    # Only the planner consumes window-check metadata. Never pass it to tests.
    os.environ.pop("HW_NIGHTLY_CLI_SNAPSHOT", None)
    os.environ["PYTHONPATH"] = "."
    # Повторно проверяем ночное окно уже ПОСЛЕ получения слота hw_permit, прямо перед pytest.main.
    guarded_runner = (
        "import os, stat, sys, pytest; "
        "from datetime import datetime; "
        "from zoneinfo import ZoneInfo; "
        "h = datetime.now(ZoneInfo('Europe/Paris')).hour; "
        "ok = (h >= 23 or h < 7 or os.environ.get('HW_NIGHTLY_FORCE_OWNER') == '1' "
        "or os.environ.get('HW_RUNNER_KIND') == 'github-hosted'); "
        "exec('''if not ok and os.environ.get('GITHUB_ACTIONS') == 'true':\n"
        " try:\n"
        "  fd = os.open('/etc/hw-ci/host-class', os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))\n"
        "  with os.fdopen(fd, 'r', encoding='utf-8') as f:\n"
        "   st = os.fstat(f.fileno())\n"
        "   if stat.S_ISREG(st.st_mode) and st.st_uid == 0 and (st.st_mode & 0o022) == 0:\n"
        "    ok = 'HW_CI_DAYTIME_FULL_ALLOWED=1' in f.read().splitlines()\n"
        " except (OSError, UnicodeDecodeError):\n"
        "  pass\n'''); "
        "sys.stderr.write('Остановлено после ожидания слота: вне ночного окна Europe/Paris\\n') if not ok else None; "
        "sys.exit(1) if not ok else None; "
        "import runpy; "
        "run = runpy.run_path(sys.argv[1])['run']; "
        "sys.exit(run(sys.argv[5:], *sys.argv[2:5]))"
    )
    wait = WAIT_SECONDS
    if os.environ.get("HW_NIGHTLY_FORCE_OWNER") != "1" and window_enforced():
        wait = min(wait, remaining_seconds() - RUN_SECONDS - 300)
        if wait <= 0:
            print("Insufficient night window for a full shard and cleanup", file=sys.stderr)
            return 124
    # Reserve cleanup time, never extend the original combined waiting + execution budget.
    deadline = time.monotonic() + wait + RUN_SECONDS
    progress = args.progress_dir
    prior = progress / "previous" / "progress.txt" if progress else None
    if progress:
        progress.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime = RUN_SECONDS
    evidence = progress / "recheck" if progress else None
    if evidence and (evidence.exists() or evidence.is_symlink()):
        print("Unexpected pre-existing retry evidence", file=sys.stderr)
        return 1
    for attempt in (1, 2):
        journal = progress / f"part-{attempt}" if progress else None
        stats: dict = {"clean": None}
        rc, not_run = hw_permit.run_result(
            "tests",
            [sys.executable, "-c", guarded_runner, str(ROOT / ".github/checks/nightly_progress.py"),
             args.shard, str(prior or ""), str(journal or ""), *targets,
             "-o", "faulthandler_timeout=900", "-q"],
            timeout_s=wait, max_runtime_s=runtime, stats=stats,
        )
        print(f"Shard {args.shard}: admission_wait_s={stats.get('wait_s', 'unavailable')}, "
              f"execution_s={stats.get('run_s', 'unavailable')}, exit={rc}, not_run={not_run}", flush=True)
        if progress and not not_run and stats.get("clean") is not True:
            print("::error::Child cleanup unconfirmed. Cannot reuse or publish a live journal.", flush=True)
            return rc or 70
        # Only export after cleanup. Keep the interruption visible and do not
        # restart a cancelled process. The next attempt validates the full plan.
        interrupted = {
            -signal.SIGKILL, -signal.SIGTERM, -signal.SIGHUP, -signal.SIGINT,
            128 + signal.SIGTERM, 128 + signal.SIGHUP, 128 + signal.SIGINT,
        }
        if progress and not not_run and rc in interrupted:
            export_progress(progress, journal)
        if (rc == 1 and attempt == 1 and progress and not not_run
                and evidence.is_file() and not evidence.is_symlink() and evidence.stat().st_size <= 715):
            original = evidence.read_bytes()
            for phase in ("isolated", "confirm"):
                remaining = int(deadline - time.monotonic()) - 60
                if os.environ.get("HW_NIGHTLY_FORCE_OWNER") != "1" and window_enforced():
                    remaining = min(remaining, remaining_seconds() - 300)
                if remaining < 600:
                    return rc
                limit = min(900 if phase == "isolated" else RUN_SECONDS, remaining - 300)
                proof = {"clean": None}
                result, refused = hw_permit.run_result(
                    "tests",
                    [sys.executable, "-c", guarded_runner, str(ROOT / ".github/checks/nightly_progress.py"),
                     args.shard, str(progress / "recheck"), str(progress / phase), *targets,
                     "-o", "faulthandler_timeout=900", "-q"],
                    timeout_s=min(WAIT_SECONDS, remaining - limit), max_runtime_s=limit, stats=proof,
                )
                print(f"Night recheck {phase}: exit={result}, not_run={refused}", flush=True)
                if (result or refused or proof.get("clean") is not True or evidence.is_symlink()
                        or not evidence.is_file() or evidence.read_bytes() != original):
                    return rc
            message = "Possible flaky test: isolated retry and full fresh shard passed. Inspect the first failure."
            print("::warning::" + message, flush=True)
            try:
                if output := os.environ.get("GITHUB_OUTPUT"):
                    with open(output, "a", encoding="utf-8") as handle:
                        print("recovered=true", file=handle)
                elif os.environ.get("GITHUB_ACTIONS") == "true":
                    return rc
                if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
                    with open(summary, "a", encoding="utf-8") as handle:
                        print(message, file=handle)
            except OSError:
                print("::error::Could not record recovery. Keeping the original failure.")
                return rc
            return 0
        if rc != 124:
            return rc
        reason = "admission timeout" if not_run else "execution timeout"
        print(f"Shard {args.shard}: {reason} (wait limit {wait}s, run limit {runtime}s)", file=sys.stderr)
        if not progress:
            return rc
        # The child may itself return 124. Never retry a test failure or a short command.
        if not_run:
            break
        if stats.get("run_s", 0) < runtime:
            return rc
        current = checkpoint(journal)
        if not current:
            return rc
        older = checkpoint(prior)
        prior = journal
        if older and set(current.splitlines()[1:]) <= set(older.splitlines()[1:]):
            print("No new passes since restore. Preserve progress without occupying another slot.")
            break
        if not 0 <= time.time() - journal.stat().st_mtime < 300:
            print("::error::No recent progress. Keeping the timeout visible instead of retrying a possible hang.")
            break
        remaining = int(deadline - time.monotonic()) - 60
        if os.environ.get("HW_NIGHTLY_FORCE_OWNER") != "1" and window_enforced():
            remaining = min(remaining, remaining_seconds() - 300)
        if attempt == 2 or remaining < 600:
            break
        # Acquire a fresh permit, at normal priority. Keep time for both admission and cleanup.
        runtime = min(RUN_SECONDS, remaining - 300)
        wait = remaining - runtime
        print("::warning::Execution limit interrupted a check. Resuming once within the original budget.", flush=True)
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            try:
                with open(summary, "a", encoding="utf-8") as handle:
                    handle.write("Execution timed out. A continuation was requested. Check the interrupted test even if it passed later.\n")
            except OSError:
                print("::warning::Could not append the timeout to the job summary.", flush=True)
    export_progress(progress, prior)
    return 124


if __name__ == "__main__":
    raise SystemExit(main())
