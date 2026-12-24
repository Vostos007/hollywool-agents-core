#!/usr/bin/env python3
"""Run current auth46 and preserved containment70 against final source snapshots."""
import argparse
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parent


def run_owned(command, env, timeout):
    # These test commands may create fake workers. A new POSIX session belongs
    # only to this fixture; a timeout must not strand its owned worker children.
    if os.name != "posix":
        raise RuntimeError("This synthetic worker runner requires POSIX session cleanup")
    proc = subprocess.Popen(command, env=env, start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        print("OWNED_FIXTURE_TIMEOUT: terminating this test session", flush=True)
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        # Keep the leader unreaped until both group signals have been sent.
        # Its reserved PID prevents this group/session ID being reused while
        # children can still outlive a leader that already handled SIGTERM.
        time.sleep(0.25)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            print("OWNED_FIXTURE_TIMEOUT: cleanup unconfirmed", flush=True)
        return 124


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--containment", required=True, type=Path)
    args = parser.parse_args()
    containment = args.containment.resolve()
    with tempfile.TemporaryDirectory(prefix="companion-current-tests-") as tmp:
        tmp = Path(tmp)
        env = dict(os.environ, TMPDIR=str(tmp), AUTH_PROBE_SOURCE=str(ROOT / "patched"))
        result = run_owned(
            ["node", "--test", "--test-reporter=tap", str(ROOT / "auth-probe.test.mjs")],
            env=env, timeout=240
        )
        if result:
            return result
        # Preserve the original70 file; relocate only its temporary copy and
        # execute it against the same final source bytes used by auth46.
        original = (containment / "regression.test.mjs").read_text()
        relocated = original.replace("/workspace/shared/companion-local-fixes-20261030", str(tmp))
        test = tmp / "regression.test.mjs"
        test.write_text(relocated)
        shutil.copyfile(containment / "process-worker.mjs", tmp / "process-worker.mjs")
        env["SOURCE_DIR"] = str(ROOT / "patched/plugins/codex/scripts/lib")
        return run_owned(
            ["node", "--test", "--test-reporter=tap", str(test)],
            env=env, timeout=240  # longer than the 60 s guards of its process tests
        )


if __name__ == "__main__":
    raise SystemExit(main())
