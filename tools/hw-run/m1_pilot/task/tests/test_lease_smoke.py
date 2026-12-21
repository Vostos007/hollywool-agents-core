"""Смоук-тест: start_job запускает переданный runner."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lease  # noqa: E402


def test_start_job_runs_runner():
    calls = []
    lease.start_job(lambda: calls.append(1))
    assert calls == [1]
