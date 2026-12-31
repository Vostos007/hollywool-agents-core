"""_uncommitted_at: конец задания — finished_at из status.json (#1258).

Прежний расчёт started_at + elapsed_s считает подготовку дважды (elapsed_s идёт от создания
задания, started_at — уже после подготовки) и выходит позже настоящего конца: коммит
координатора сразу после задания отвергался. finished_at раннера — настоящий конец; старый
расчёт остаётся только записям без этого поля."""
import json
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS / "hw-run"))
import hw_review_runtime  # noqa: E402

HEAD = "a" * 40
JOB = "job-20260101T000000-000001"


def _job(root: Path, *, finished_at=..., committed=False) -> Path:
    job = root / JOB
    job.mkdir(mode=0o700, parents=True)
    receipt = {
        "mode": "implementation", "status": "ok", "agent": "composer-cursor",
        "resolved_model_id": "composer-2.5", "model_key": "composer-2.5",
        "head_start": "b" * 40 if committed else HEAD, "head_end": HEAD,
        "started_at": 1000.25, "elapsed_s": 100.5,  # прежний расчёт: 1100
        "runtime_proof": {"observed_model": "Composer 2.5"},
    }
    (job / "result.json").write_text(json.dumps(receipt))
    if finished_at is not ...:
        status = {"state": "done", "started_at": 1000.25, "duration_s": 100.5}
        if finished_at is not None:
            status["finished_at"] = finished_at
        (job / "status.json").write_text(json.dumps(status))
    return job


def _uncommitted(root: Path, monkeypatch) -> int | None:
    monkeypatch.setenv("HW_RUN_JOBS", str(root))
    return hw_review_runtime.authors([JOB])[0]["uncommitted_at"]


def test_the_end_is_finished_at_from_status_json(tmp_path, monkeypatch):
    # 1050 — настоящий конец; прежний расчёт давал 1100, позже настоящего (#1258)
    _job(tmp_path, finished_at=1050.75)
    assert _uncommitted(tmp_path, monkeypatch) == 1050


def test_records_without_the_field_keep_the_old_calculation(tmp_path, monkeypatch):
    _job(tmp_path / "no-status")  # status.json нет вовсе — старая запись
    assert _uncommitted(tmp_path / "no-status", monkeypatch) == 1100
    _job(tmp_path / "no-field", finished_at=None)  # поля в записи нет
    assert _uncommitted(tmp_path / "no-field", monkeypatch) == 1100
    _job(tmp_path / "broken", finished_at="1050.75")  # не число — как без поля
    assert _uncommitted(tmp_path / "broken", monkeypatch) == 1100
    _job(tmp_path / "infinite", finished_at=float("inf"))  # 1e309 в JSON
    assert _uncommitted(tmp_path / "infinite", monkeypatch) == 1100


def test_a_job_that_committed_is_never_uncommitted(tmp_path, monkeypatch):
    _job(tmp_path, finished_at=1050.0, committed=True)  # head_start != head_end
    assert _uncommitted(tmp_path, monkeypatch) is None


@pytest.mark.parametrize("start,want", [("b" * 40, None), (HEAD, 1050)])
def test_a_commit_of_an_earlier_attempt_counts(tmp_path, monkeypatch, start, want):
    """Коммит, сделанный до автоповтора, — тоже коммит задания: итоговая квитанция его не видит."""
    job = _job(tmp_path, finished_at=1050.0)
    receipt = json.loads((job / "result.json").read_text())
    (job / "attempt-1").mkdir()
    (job / "attempt-1" / "result.json").write_text(json.dumps({**receipt, "head_start": start}))
    assert _uncommitted(tmp_path, monkeypatch) == want
