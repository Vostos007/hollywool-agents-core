"""Лаунчер координатора ставит HW_ROLE=coordinator и не добавляет меток полос."""
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(os.environ.get("HW_ROOT") or Path(__file__).resolve().parents[2])
BIN = Path(os.environ.get("HW_COORD_BIN", ROOT / "bin" / "hw-coordinator"))


def _run_launcher(tmp_path, extra_env):
    fake = tmp_path / "claude"
    fake.write_text('#!/bin/sh\nenv | grep -E "^(LANE_|HW_ROLE)" | sort\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", **extra_env}
    return subprocess.run(["sh", str(BIN)], env=env, capture_output=True, text=True, check=True).stdout


def test_launcher_marks_the_coordinator_role(tmp_path):
    out = _run_launcher(tmp_path, {})
    assert "HW_ROLE=coordinator" in out
    assert "LANE_" not in out
