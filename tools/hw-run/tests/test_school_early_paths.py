"""Выбранная школа сохраняется до запуска и при отказах подготовки."""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run
import hw_scores
import hw_events
from test_hw_run import fake, plain_env  # noqa: F401


@pytest.mark.parametrize("school", ["ecc", "ub", "matt", "poteto"])
@pytest.mark.parametrize("path", ["before_start", "bwrap", "runner_gone"])
def test_school_in_early_paths(plain_env, tmp_path, monkeypatch, school, path):
    events = []
    monkeypatch.setattr(hw_events, "_write_event", lambda record, cfg, now: events.append(record))
    work = tmp_path / "work"
    work.mkdir()
    fake(plain_env, "pi", "exit 0\n")

    def refusal(*args, **kwargs):
        raise hw_run.RouteRefusal("review refused (confinement: refused): test")

    if path == "before_start":
        monkeypatch.setattr(hw_run, "require_sandbox", refusal)
    else:
        monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))

        def prefix(tools, exe, cwd, job, extra=None, **kwargs):
            status = json.loads((job / "status.json").read_text())
            assert status["school"] == status["preset"] == school
            visible = hw_run.job_status(job)
            assert visible["school"] == visible["preset"] == school
            if path == "runner_gone":
                status["runner_pid"] = 999999999
                (job / "status.json").write_text(json.dumps(status))
                recovered = hw_run.job_status(job)
                assert recovered["reason"] == "runner_gone"
                result = json.loads((job / "result.json").read_text())
                assert result["school"] == result["preset"] == school
                assert events[-1]["school"] == events[-1]["preset"] == school
            refusal()

        monkeypatch.setattr(hw_run, "bwrap_prefix", prefix)
    with pytest.raises(hw_run.RouteRefusal):
        hw_run.run_task("glm-pi", "hi", task_mode="review", workdir=work, school=school)
    records = hw_scores.read_records()
    assert records[-1]["school"] == school


def _dead_job(job_id: str, request: dict) -> Path:
    """Задание с мёртвым раннером: статус без школы (старый формат), квитанция — с preset."""
    job = Path(os.environ["HW_RUN_JOBS"]) / job_id
    job.mkdir(parents=True)
    (job / "status.json").write_text(
        json.dumps({"state": "running", "pid": 999999999, "runner_pid": 999999998}), encoding="utf-8")
    (job / "request.json").write_text(json.dumps(request), encoding="utf-8")
    (job / "stderr.txt").write_text("boom\n", encoding="utf-8")
    return job


def test_recovered_result_takes_school_from_request(plain_env, monkeypatch):
    """Квитанция восстановления (раннер умер до публикации running) берёт школу из
    request.json, как вид работы: в статусе школы ещё нет, preset есть (ревью #665)."""
    events = []
    monkeypatch.setattr(hw_events, "_write_event", lambda record, cfg, now: events.append(record))
    job = _dead_job("job-lost-old", {"agent": "glm-worker", "work_kind": "bugfix", "preset": "matt"})
    assert hw_run.job_status(job)["school"] == "ub"  # в статусе школы нет — прежнее чтение
    result = hw_run.job_result(job)
    assert result["recovered"] is True
    assert result["school"] == result["preset"] == "matt"  # школа — из квитанции запроса
    assert events[-1]["school"] == events[-1]["preset"] == "matt"


def test_mid_run_events_take_school_from_request(plain_env, monkeypatch):
    """События по ходу задания (model_switch, limit_date_invalid) школу в словаре не несут —
    доезжает из request.json тем же восстановлением, что и вид работы (ревью #665)."""
    events = []
    monkeypatch.setattr(hw_events, "_write_event", lambda record, cfg, now: events.append(record))
    job = _dead_job("job-events", {"agent": "glm-worker", "school": "matt", "preset": "matt"})
    hw_run.append_job_event(job, {"job_id": job.name, "agent": "glm-worker", "model_key": "glm-5.3-flash",
                                  "mode": "implementation", "status": "ok", "reason": "model_switch",
                                  "switch_state": "verified"})
    hw_run.append_job_event(job, {"job_id": job.name, "agent": "glm-worker", "model_key": "glm-5.3-flash",
                                  "mode": "implementation", "status": "failed", "reason": "limit_date_invalid"})
    assert [(event["reason"], event["school"], event["preset"]) for event in events] == [
        ("model_switch", "matt", "matt"), ("limit_date_invalid", "matt", "matt")]
