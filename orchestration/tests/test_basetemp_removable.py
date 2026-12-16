"""Bound nested test processes and preserve both output tails on timeout."""
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _text(chunk):
    if chunk is None:
        return ""
    return chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else chunk


def run_nested(cmd, timeout):
    """Вложенный запуск с пределом по времени: зависший дочерний pytest не держит CI вечно."""
    try:
        return subprocess.run(
            cmd, cwd=REPO, capture_output=True, text=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(
            f"вложенный запуск не уложился в {timeout} с и был убит.\n"
            f"stdout:\n{_text(exc.stdout)[-2000:]}\nstderr:\n{_text(exc.stderr)[-2000:]}"
        )


def test_hung_nested_run_fails_loudly_with_timeout_and_output_tail():
    code = "import sys, time; print('tail-out'); sys.stderr.write('tail-err'); sys.stdout.flush(); sys.stderr.flush(); time.sleep(30)"
    with pytest.raises(pytest.fail.Exception) as info:
        run_nested([sys.executable, "-c", code], 1)
    message = str(info.value)
    assert "1 с" in message
    assert "tail-out" in message and "tail-err" in message
