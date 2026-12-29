"""Regression tests for orchestration/systemd-user/ci-paid-audit.service."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "orchestration" / "systemd-user" / "ci-paid-audit.service"


def _exec_start_command(text: str) -> str:
    match = re.search(r"^ExecStart=/bin/sh -c '([^']+)' (\S+) %h$", text, re.M)
    assert match, f"unexpected ExecStart format:\n{text}"
    # systemd unescapes $$ -> $ before passing the argument to /bin/sh.
    return match.group(1).replace("$$", "$"), match.group(2)


def test_unit_uses_pinned_hw_run_release_not_dev_checkout():
    text = UNIT.read_text(encoding="utf-8")
    assert "%h/Dev/hollywool-agents" not in text
    assert "WorkingDirectory=%h/Dev/hollywool-agents" not in text
    assert "readlink -e" in text
    assert "ci_paid_runner_audit.py" in text
    assert "--host-check" in text
    _exec_start_command(text)


def test_exec_start_runs_audit_from_resolved_release(tmp_path):
    text = UNIT.read_text(encoding="utf-8")
    cmd, argv0 = _exec_start_command(text)
    home = tmp_path / "home"
    release = tmp_path / "releases" / "hw-run-release-test"
    (release / "bin").mkdir(parents=True)
    (release / "orchestration").mkdir(parents=True)
    fake_bin = release / "bin" / "hw-run"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    marker = tmp_path / "called.txt"
    audit = release / "orchestration" / "ci_paid_runner_audit.py"
    audit.write_text(
        f"import sys\nfrom pathlib import Path\nPath({str(marker)!r}).write_text(' '.join(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "hw-run").symlink_to(fake_bin)

    proc = subprocess.run(["/bin/sh", "-c", cmd, argv0, str(home)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8") == "--host-check"


def test_exec_start_fails_closed_on_broken_symlink_or_missing_script(tmp_path):
    text = UNIT.read_text(encoding="utf-8")
    cmd, argv0 = _exec_start_command(text)

    # Broken symlink
    home_broken = tmp_path / "home_broken"
    (home_broken / ".local" / "bin").mkdir(parents=True)
    (home_broken / ".local" / "bin" / "hw-run").symlink_to(tmp_path / "nonexistent" / "bin" / "hw-run")
    proc_broken = subprocess.run(["/bin/sh", "-c", cmd, argv0, str(home_broken)], capture_output=True, text=True)
    assert proc_broken.returncode != 0

    # Valid symlink but missing ci_paid_runner_audit.py in resolved release
    home_missing = tmp_path / "home_missing"
    rel = tmp_path / "rel_missing"
    (rel / "bin").mkdir(parents=True)
    fake_bin = rel / "bin" / "hw-run"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    (home_missing / ".local" / "bin").mkdir(parents=True)
    (home_missing / ".local" / "bin" / "hw-run").symlink_to(fake_bin)
    proc_missing = subprocess.run(["/bin/sh", "-c", cmd, argv0, str(home_missing)], capture_output=True, text=True)
    assert proc_missing.returncode != 0
    assert not os.path.exists(tmp_path / "called.txt")
