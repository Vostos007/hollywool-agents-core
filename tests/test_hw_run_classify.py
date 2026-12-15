"""Классификатор исхода задания hw-run: категории, окна лимитов, until, очистка.

Фикстуры — каталоги заданий в tmp_path (``HW_RUN_JOBS``), без живых заданий и
сети. Все секреты в фикстурах вымышленные; часть строк собирается конкатенацией,
потому что гейты no_secrets/no_absolute_paths запрещают литералы даже в тестах.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CLASSIFY_SCRIPT = REPO_ROOT / "tools" / "claude-plugins" / "hw-run" / "scripts" / "hw_run_classify.py"


def load_classify_module():
    spec = importlib.util.spec_from_file_location("hw_run_classify", CLASSIFY_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "jobs"
    root.mkdir()
    monkeypatch.setenv("HW_RUN_JOBS", str(root))
    return root


def make_job(jobs: Path, name: str, *, status: dict | None = None, result: dict | None = None,
             stderr: str | None = None) -> Path:
    job = jobs / name
    job.mkdir(parents=True)
    if status is not None:
        (job / "status.json").write_text(json.dumps(status), encoding="utf-8")
    if result is not None:
        (job / "result.json").write_text(json.dumps(result), encoding="utf-8")
    if stderr is not None:
        (job / "stderr.txt").write_text(stderr, encoding="utf-8")
    return job


def run_classify(job: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CLASSIFY_SCRIPT), "classify", job],
        capture_output=True, text=True, timeout=60, check=False,
    )


def classify_dir(jobs: Path, name: str) -> dict:
    return load_classify_module().classify(name)


def test_cancelled_is_not_degraded(jobs: Path) -> None:
    name = "job-20260101T000012-aaaaab"
    make_job(jobs, name, status={"state": "cancelled"},
             result={"status": "failed", "reason": "cancelled", "rc": 1})
    assert classify_dir(jobs, name)["category"] == "cancelled"


@pytest.mark.parametrize(
    ("status", "result", "stderr", "expected"),
    [
        pytest.param({"state": "done"}, {"status": "failed", "reason": "cancelled", "rc": 1},
                     "429 rate limit", "cancelled", id="cancel_with_limit_text"),
        pytest.param({"state": "done"}, {"status": "failed", "reason": "cancelled", "rc": 2},
                     None, "cancelled", id="cancel_with_rc2"),
        pytest.param({"state": "cancelled"}, {"status": "failed", "reason": "stalled", "rc": 1},
                     None, "cancelled", id="cancel_state_only"),
        pytest.param({"state": "cancelled"}, None, None, "cancelled", id="cancel_state_no_result"),
        pytest.param({"state": "done"}, {"status": "cancelled", "rc": 2},
                     None, "cancelled", id="cancel_result_status"),
        pytest.param({"state": "done"}, {"status": "failed", "reason": "limit", "rc": 1},
                     None, "limit_unknown", id="limit"),
        pytest.param({"state": "done"}, {"status": "failed", "reason": "timeout", "rc": 1},
                     None, "degraded", id="timeout"),
        pytest.param({"state": "done"}, {"status": "failed", "reason": "stalled", "rc": 1},
                     None, "degraded", id="stalled"),
        pytest.param({"state": "done"}, {"status": "failed", "reason": "error", "rc": 2},
                     None, "launch_error", id="rc2"),
    ],
)
def test_cancellation_precedes_other_outcomes(jobs: Path, status: dict, result: dict | None,
                                               stderr: str | None, expected: str) -> None:
    name = "job-20260101T000012-aaaaac"
    make_job(jobs, name, status=status, result=result, stderr=stderr)
    assert classify_dir(jobs, name)["category"] == expected


def test_review_oversize_result_is_not_ok(jobs: Path) -> None:
    name = 'job-20260101T000012-aaaaaa'
    job = make_job(jobs, name, status={'state': 'done'}, result={'status': 'ok'})
    (job / 'result.json').write_text('x' * (1024 * 1024 + 1))
    assert classify_dir(jobs, name)['category'] != 'ok'


def test_rate_limited_reason_is_degraded_not_a_quota_window(jobs: Path) -> None:
    # hw-run различает предел частоты (rate_limited: повтор после паузы) и исчерпанную квоту
    # (limit): причина не читается как признак окна квоты.
    name = 'job-20260101T000012-aaaaae'
    make_job(jobs, name, status={'state': 'failed'},
             result={'status': 'failed', 'reason': 'rate_limited', 'rc': 0, 'answer': ''})
    outcome = classify_dir(jobs, name)
    assert outcome['category'] == 'degraded' and outcome['detail'] == 'rate_limited'
    assert outcome['until'] is None


def test_review_runner_gone_is_launch_error(jobs: Path) -> None:
    name = 'job-20260101T000011-aaaaaa'
    make_job(jobs, name, status={'state': 'lost'},
             result={'status': 'failed', 'reason': 'runner_gone', 'answer': ''})
    assert classify_dir(jobs, name)['category'] == 'launch_error'


def test_review_untrusted_files_are_bounded_and_not_symlinks(jobs: Path, tmp_path: Path) -> None:
    module = load_classify_module()
    target = tmp_path / "target"
    target.write_text('{"status":"ok"}')
    link = tmp_path / "link"
    link.symlink_to(target)
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert module.view._read_json_at(fd, "link") == {}  # файл-симлинк не читается
        target.write_text('{"status":"ok", "answer":"' + "x" * (1024 * 1024) + '"}')
        assert module.view._read_json_at(fd, "target") == {}  # больше 1 МиБ
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        assert module.view._read_json_at(fd, "fifo") == {}  # не обычный файл
    finally:
        os.close(fd)


def test_review_job_dir_symlink_outside_is_not_classified(jobs: Path, tmp_path: Path) -> None:
    """Находка Codex 3: каталог задания — симлинк наружу: файлы не читаются."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "status.json").write_text(json.dumps({"state": "done", "rc": 0}))
    (outside / "result.json").write_text(json.dumps(
        {"status": "ok", "rc": 0, "answer": "FAKE_TOKEN=fictional", "agent": "a1"}))
    jobs.mkdir(exist_ok=True)
    link = jobs / "job-20260101T000005-ffffaa"
    link.symlink_to(outside)
    outcome = classify_dir(jobs, link.name)
    assert outcome["category"] == "launch_error"
    done = run_classify(link.name)
    assert done.returncode == 0
    assert "fictional" not in done.stdout + done.stderr


# --- окна лимитов ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "where", "expected"),
    [
        ("rate limit reached, resets in 5h", "reason", "limit_5h"),
        ("rate limit reached, resets in 5 hours", "reason", "limit_5h"),
        ("превышен лимит, окно 5 час", "reason", "limit_5h"),
        ("quota exceeded, try again next week", "stderr_tail", "limit_week"),
        ("usage limit reached for this month", "answer", "limit_month"),
        ("429 too many requests", "reason", "limit_unknown"),
    ],
)
def test_limit_window_by_text_near_marker(jobs: Path, text: str, where: str,
                                          expected: str) -> None:
    result = {"job_id": "j", "status": "failed", "rc": 1, "reason": "boom",
              "answer": "answer text"}
    result[where] = text
    make_job(jobs, "job-20260101T000001-aaaaaa", status={"state": "done"}, result=result)
    outcome = classify_dir(jobs, "job-20260101T000001-aaaaaa")
    assert outcome["category"] == expected
    assert outcome["detail"] is None


def test_limit_found_in_stderr_file(jobs: Path) -> None:
    make_job(jobs, "job-20260101T000001-aaaaab",
             status={"state": "done"},
             result={"status": "failed", "rc": 1, "reason": "boom", "answer": "x"},
             stderr="quota exceeded, weekly cap")
    outcome = classify_dir(jobs, "job-20260101T000001-aaaaab")
    assert outcome["category"] == "limit_week"


def test_until_relative_from_finished_at(jobs: Path) -> None:
    finished = 1_700_000_000.0
    make_job(jobs, "job-20260101T000001-aaaaac",
             status={"state": "done", "finished_at": finished},
             result={"status": "failed", "rc": 1, "reason": "rate limit; try again in 3 hours"})
    outcome = classify_dir(jobs, "job-20260101T000001-aaaaac")
    expected = (datetime.fromtimestamp(finished) + timedelta(hours=3)).isoformat()
    assert outcome["until"] == expected


def test_until_relative_from_file_mtime(jobs: Path) -> None:
    make_job(jobs, "job-20260101T000001-aaaaad",
             status={"state": "done"},
             result={"status": "failed", "rc": 1, "reason": "boom"},
             stderr="rate limit; try again in 2 hours")
    outcome = classify_dir(jobs, "job-20260101T000001-aaaaad")
    parsed = datetime.fromisoformat(outcome["until"])
    assert abs(parsed - (datetime.now() + timedelta(hours=2))) < timedelta(minutes=5)


def test_until_absolute_iso_date(jobs: Path) -> None:
    make_job(jobs, "job-20260101T000001-aaaaae",
             status={"state": "done"},
             result={"status": "failed", "rc": 1, "answer": "quota exceeded. resets at 2030-01-02 03:04"})
    outcome = classify_dir(jobs, "job-20260101T000001-aaaaae")
    assert outcome["category"] == "limit_unknown"
    assert outcome["until"] == "2030-01-02T03:04:00"


def test_limit_without_hint_has_no_until(jobs: Path) -> None:
    make_job(jobs, "job-20260101T000001-aaaaaf",
             status={"state": "done"},
             result={"status": "failed", "rc": 1, "reason": "429"})
    outcome = classify_dir(jobs, "job-20260101T000001-aaaaaf")
    assert outcome["category"] == "limit_unknown"
    assert outcome["until"] is None


# --- reason=limit: метка лимита из hw_run.py (LIMIT_RE) --------------------------


def test_reason_limit_without_markers_is_limit_unknown(jobs: Path) -> None:
    """hw_run.py пишет reason=limit по LIMIT_RE без окна; classify видит лимит
    даже без текстовых маркеров, а не degraded."""
    name = "job-20260101T000010-eeeeee"
    make_job(jobs, name, status={"state": "done"},
             result={"status": "failed", "rc": 1, "reason": "limit", "answer": ""})
    outcome = classify_dir(jobs, name)
    assert outcome["category"] == "limit_unknown"
    assert outcome["detail"] is None


def test_reason_limit_window_still_taken_from_text(jobs: Path) -> None:
    """reason=limit плюс текст окна в stderr.txt — категория и окно по тексту."""
    name = "job-20260101T000010-eeeeef"
    make_job(jobs, name, status={"state": "done"},
             result={"status": "failed", "rc": 1, "reason": "limit", "answer": ""},
             stderr="rate limit, resets in 5 hours")
    outcome = classify_dir(jobs, name)
    assert outcome["category"] == "limit_5h"
    assert outcome["until"] is not None


def test_reason_exit_nonzero_is_still_degraded(jobs: Path) -> None:
    """Отрицательный: служебная метка без признака лимита — degraded, не лимит."""
    name = "job-20260101T000010-eeeeed"
    make_job(jobs, name, status={"state": "done"},
             result={"status": "failed", "rc": 1, "reason": "exit_nonzero"})
    outcome = classify_dir(jobs, name)
    assert outcome["category"] == "degraded"


# --- degraded -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("result", "detail"),
    [
        ({"status": "ok", "answer": ""}, "empty"),
        ({"status": "ok", "answer": "   \n  "}, "empty"),
        ({"status": "ok", "answer": "текст", "complete": False}, "truncated"),
        ({"status": "ok", "answer": "same\n" * 5}, "repeats"),
        ({"status": "ok", "answer": "норма", "effort_match": False}, "effort_mismatch"),
        ({"status": "ok", "answer": "норма", "runtime_proof": {"model_match": False}},
         "model_mismatch"),
        ({"status": "failed", "reason": ""}, "refusal_without_reason"),
        ({"status": "failed", "reason": None}, "refusal_without_reason"),
    ],
)
def test_degraded_subreasons(jobs: Path, result: dict, detail: str) -> None:
    make_job(jobs, "job-20260101T000002-bbbbbb",
             status={"state": "done", "rc": 0}, result=result)
    outcome = classify_dir(jobs, "job-20260101T000002-bbbbbb")
    assert outcome["category"] == "degraded"
    assert outcome["detail"] == detail


@pytest.mark.parametrize(
    "result",
    [
        {"status": "ok", "rc": 0, "job_id": "job-20260101T000002-bbbbbe",
         "answer": "same\n" * 4},  # четыре повтора — ещё не деградация
        {"status": "ok", "rc": 0, "job_id": "job-20260101T000002-bbbbbe",
         "answer": "готово", "complete": True,
         "effort_match": True, "runtime_proof": {"model_match": True}},
    ],
)
def test_healthy_results_are_ok(jobs: Path, result: dict) -> None:
    make_job(jobs, "job-20260101T000002-bbbbbe",
             status={"state": "done", "rc": 0}, result=result)
    outcome = classify_dir(jobs, "job-20260101T000002-bbbbbe")
    assert outcome["category"] == "ok"
    assert outcome["detail"] is None


def test_ok_with_limit_like_markers_in_answer_stays_ok(jobs: Path) -> None:
    """B: status ok, rc 0, полный ответ — маркеры лимита в answer не limit_*."""
    name = "job-20260101T000010-ffffff"
    limitish = "synthetic rate limit exceeded; Operation not permitted in sandbox"
    make_job(jobs, name, status={"state": "done", "rc": 0},
             result={"status": "ok", "rc": 0, "job_id": name, "complete": True,
                     "answer": limitish})
    outcome = classify_dir(jobs, name)
    assert outcome["category"] == "ok"
    assert outcome["detail"] is None


def test_failed_with_limit_like_markers_in_answer_stays_limit_unknown(jobs: Path) -> None:
    """Не-ok задания: тот же текст answer по-прежнему даёт limit_unknown."""
    name = "job-20260101T000010-aaaaab"
    limitish = "synthetic rate limit exceeded; Operation not permitted in sandbox"
    make_job(jobs, name, status={"state": "done", "rc": 1},
             result={"status": "failed", "rc": 1, "reason": "boom", "answer": limitish})
    outcome = classify_dir(jobs, name)
    assert outcome["category"] == "limit_unknown"
    assert outcome["detail"] is None


# --- C8: failed с reason — не ok; launch_error — категория launch_error -----------


def test_launch_error_result_format_is_launch_error(jobs: Path) -> None:
    """Формат _launch_failed из hw_run.py: status failed, reason launch_error,
    rc None — категория launch_error, а не ok."""
    name = "job-20260101T000008-cccccc"
    make_job(jobs, name,
             status={"state": "failed", "reason": "launch_error"},
             result={"job_id": name, "status": "failed", "reason": "launch_error",
                     "rc": None, "elapsed_s": 0.2, "answer": "",
                     "stderr_tail": "OSError EACCES", "agent": "a1"})
    outcome = classify_dir(jobs, name)
    assert outcome["category"] == "launch_error"
    assert outcome["detail"] == "launch_error"


def test_failed_with_nonempty_reason_is_never_ok(jobs: Path) -> None:
    """C8: любой status != ok с непустым reason — не ok: hw-run пишет в reason
    служебные метки (exit_nonzero, stalled…), а не вердикт задачи."""
    name = "job-20260101T000009-dddddd"
    make_job(jobs, name, status={"state": "done", "rc": 1},
             result={"status": "failed", "rc": 1, "reason": "exit_nonzero",
                     "answer": "готово"})
    outcome = classify_dir(jobs, name)
    assert outcome["category"] == "degraded"
    assert outcome["detail"] == "exit_nonzero"


# --- launch_error и порядок проверок ---------------------------------------------


@pytest.mark.parametrize(
    ("status", "result", "detail"),
    [
        ({"state": "failed"}, None, "no_result"),
        ({"state": "running"}, None, "no_result"),
        ({"state": "done"}, {"status": "refused", "rc": 2, "reason": "unknown agent"}, "refused"),
        ({"state": "done"}, {"status": "failed", "rc": 2, "reason": "boom"}, "rc_2"),
        # порядок: launch_error старше лимита
        ({"state": "done"},
         {"status": "failed", "rc": 2, "reason": "rate limit exceeded"}, "rc_2"),
    ],
)
def test_launch_error(jobs: Path, status: dict, result: dict | None, detail: str) -> None:
    name = "job-20260101T000003-cccccc"
    make_job(jobs, name, status=status, result=result)
    outcome = classify_dir(jobs, name)
    assert outcome["category"] == "launch_error"
    assert outcome["detail"] == detail


def test_missing_result_with_done_state_is_not_ok(jobs: Path) -> None:
    """Fail-closed: без result.json нет доказательства успеха (раньше было ok)."""
    make_job(jobs, "job-20260101T000003-cccccd", status={"state": "done", "rc": 0})
    outcome = classify_dir(jobs, "job-20260101T000003-cccccd")
    assert outcome["category"] == "degraded"
    assert outcome["detail"] == "not_ok_status"


# --- fail-closed: ok только по доказанному успеху -------------------------------

_JN = "job-20260101T000020-abcdef"


def _healthy_result(**over: object) -> dict:
    base = {"status": "ok", "rc": 0, "job_id": _JN, "complete": True, "answer": "готово"}
    base.update(over)
    return {k: v for k, v in base.items() if v is not ...}


def _healthy_status(**over: object) -> dict:
    base = {"state": "done", "rc": 0}
    base.update(over)
    return {k: v for k, v in base.items() if v is not ...}


def test_fail_closed_healthy_is_ok(jobs: Path) -> None:
    make_job(jobs, _JN, status=_healthy_status(), result=_healthy_result())
    outcome = classify_dir(jobs, _JN)
    assert (outcome["category"], outcome["detail"]) == ("ok", None)


@pytest.mark.parametrize(
    ("status", "result", "detail"),
    [
        pytest.param(_healthy_status(), _healthy_result(rc=None), "rc_not_zero", id="rc_none"),
        pytest.param(_healthy_status(), _healthy_result(rc=1), "rc_not_zero", id="rc_1"),
        pytest.param(_healthy_status(), _healthy_result(rc=False), "rc_not_zero", id="rc_false"),
        pytest.param(_healthy_status(), _healthy_result(rc="0"), "rc_not_zero", id="rc_str"),
        pytest.param(_healthy_status(rc=0), _healthy_result(rc=None), "rc_not_zero",
                     id="rc_none_status_zero"),
        pytest.param(_healthy_status(survivors_unverified=True), _healthy_result(),
                     "survivors_unverified", id="survivors_status"),
        pytest.param(_healthy_status(), _healthy_result(survivors_unverified=True),
                     "survivors_unverified", id="survivors_result"),
        pytest.param(_healthy_status(), _healthy_result(job_id="job-20260101T000021-abcdef"),
                     "job_id_mismatch", id="job_id_other"),
        pytest.param(_healthy_status(), _healthy_result(job_id=...), "job_id_mismatch",
                     id="job_id_absent"),
        pytest.param(_healthy_status(state="running"), _healthy_result(), "not_done",
                     id="state_running"),
        pytest.param(_healthy_status(state="running"), _healthy_result(status="running"),
                     "not_ok_status", id="status_running"),
        pytest.param(_healthy_status(), _healthy_result(status="lost"), "not_ok_status",
                     id="status_lost_empty_reason"),
    ],
)
def test_fail_closed_not_ok(jobs: Path, status: dict, result: dict, detail: str) -> None:
    make_job(jobs, _JN, status=status, result=result)
    outcome = classify_dir(jobs, _JN)
    assert outcome["category"] == "degraded"
    assert outcome["detail"] == detail


def test_fail_closed_rc_only_in_status_is_ok(jobs: Path) -> None:
    make_job(jobs, _JN, status=_healthy_status(rc=0), result=_healthy_result(rc=...))
    assert classify_dir(jobs, _JN)["category"] == "ok"


# --- CLI ------------------------------------------------------------------------


def test_cli_prints_contract_fields(jobs: Path) -> None:
    name = "job-20260101T000004-dddddd"
    make_job(jobs, name,
             status={"state": "done", "rc": 0},
             result={"job_id": name, "status": "ok", "rc": 0, "answer": "готово",
                     "agent": "a1"})
    done = run_classify(name)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert set(out) == {"job_id", "category", "detail", "until", "rc", "status", "agent"}
    assert out["job_id"] == name
    assert out["category"] == "ok"
    assert out["agent"] == "a1"


def test_cli_output_redacts_secrets_from_job_files(jobs: Path) -> None:
    name = "job-20260101T000004-d0ddde"
    make_job(jobs, name,
             status={"state": "done", "rc": 1},
             result={"job_id": name, "status": "failed", "rc": 1,
                     "reason": "rate limit",
                     "answer": "FAKE_TOKEN=fictional and Authorization: Bearer fictional"},
             stderr="login https://alice:demo@example.invalid ok")
    done = run_classify(name)
    assert done.returncode == 0, done.stderr
    assert "fictional" not in done.stdout + done.stderr
    assert "alice:demo" not in done.stdout + done.stderr
    out = json.loads(done.stdout)
    assert out["category"].startswith("limit_")


def test_cli_bad_job_id_exits_2_without_echo(jobs: Path) -> None:
    done = run_classify("FAKE_TOKEN=fictional")
    assert done.returncode == 2
    assert "fictional" not in done.stdout + done.stderr
    assert not list(jobs.iterdir())  # до очистки ничего не создано и не напечатано


def test_partial_is_degraded_with_reason_partial(jobs: Path) -> None:
    name = "job-20261108T102730-99555f"
    make_job(jobs, name, status={"state": "partial", "reason": "self_reported_partial", "job_id": name},
             result={"job_id": name, "status": "partial", "reason": "self_reported_partial",
                     "rc": 0, "agent": "terra-pi", "answer": "Задание выполнено частично: ОТКАЗ"})
    outcome = classify_dir(jobs, name)
    assert outcome["category"] == "degraded"
    assert outcome["detail"] == "partial"
    assert outcome["status"] == "partial"
