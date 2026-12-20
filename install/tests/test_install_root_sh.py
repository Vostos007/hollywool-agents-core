"""Read-only checks of install_root.sh input validation and timer drop-in."""

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="installer tests must not run as root")

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "platforms" / "linux" / "memory" / "install_root.sh"


def run(*args: str) -> subprocess.CompletedProcess:
    # Only the read-only report mode may reach the installer: apply writes to /etc.
    if "apply" in args:
        raise AssertionError("tests must not call install_root.sh apply")
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=60
    )


def test_bash_n() -> None:
    result = subprocess.run(["/bin/bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_dropin_restores_onbootsec() -> None:
    body = SCRIPT.read_text(encoding="utf-8")
    marker = "write_file /etc/systemd/system/systemd-tmpfiles-clean.timer.d/hourly.conf <<'EOF'\n"
    dropin = body.split(marker, 1)[1].split("\nEOF\n", 1)[0]
    lines = dropin.splitlines()
    assert lines == [
        "[Timer]", "OnUnitActiveSec=", "OnBootSec=15min", "OnUnitActiveSec=1h",
        "OnCalendar=hourly", "Persistent=true",
    ]


@pytest.mark.parametrize("bad", ["", "1x", "d1", "-1d", "1 дня", "x;y", "1d\n2d"])
def test_bad_age_refused_before_root(bad: str) -> None:
    result = run("show", "--age", bad)
    assert result.returncode == 2, (bad, result.returncode, result.stderr)


@pytest.mark.parametrize("args", [
    ("show", "--age"), ("show", "--unknown"),
    ("show", "--age", "bad", "--age", "1d"), ("invalid",),
    ("show", "show"), ("--age", "1d"), ("",),
])
def test_bad_arguments_refused_before_root(args: tuple[str, ...]) -> None:
    result = run(*args)
    assert result.returncode == 2, (args, result.returncode, result.stderr)


@pytest.mark.parametrize("good", ["1d", "90", "2w", "12h", "30m", "5s"])
def test_good_age_passes_input_validation(good: str) -> None:
    result = run("show", "--age", good)
    # Valid input passes validation and stops at the root check (exit 78), nothing else.
    assert result.returncode == 78, (good, result.returncode, result.stderr)
    assert "root" in result.stderr, result.stderr


def test_run_helper_refuses_apply() -> None:
    with pytest.raises(AssertionError):
        run("apply", "--age", "1d")
