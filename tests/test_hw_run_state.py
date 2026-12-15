"""Журнал исходов hw-run: record и health.

Исход каждого задания — отдельный файл в `~/.local/state/hw-run/wrap`
(``HOME`` и ``HW_RUN_JOBS`` теста указывают в tmp_path), roster — вымышленный
файл через ``HW_RUN_ROSTER`` (агенты a1/a2, модели m1/m2). Состояние исходного
репозитория и настоящие задания не трогаются; все имена и значения вымышленные.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
STATE_SCRIPT = REPO_ROOT / "tools" / "claude-plugins" / "hw-run" / "scripts" / "hw_run_state.py"

# Вымышленный roster: агенты a1/a2, модели m1/m2/m3 (m3 — без уровней).
ROSTER = """\
models:
  - id: a1
    can: [worker]
    hw_run:
      cli: pi
      default_model: m1
      models:
        m1:
          efforts: {low: low, max: max}
          default_effort: low
        m2:
          efforts: {low: low, high: high}
          default_effort: low
        m3:
          efforts: {}
  - id: a2
    can: [worker, reviewer]
    hw_run:
      cli: pi
      default_model: m2
      models:
        m2:
          efforts: {high: high}
          default_effort: high
"""


@pytest.fixture(autouse=True)
def session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "testsess")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def roster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "roster.yaml"
    path.write_text(ROSTER, encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(path))
    return path


@pytest.fixture
def jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "jobs"
    root.mkdir()
    monkeypatch.setenv("HW_RUN_JOBS", str(root))
    return root


def load_state_module():
    spec = importlib.util.spec_from_file_location("hw_run_state", STATE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clean_env() -> dict[str, str]:
    """Окружение без GIT_DIR/GIT_WORK_TREE: git-команды привязаны только к cwd."""
    return {
        key: value for key, value in os.environ.items()
        if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
    }


def run_state(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(STATE_SCRIPT), *argv],
        capture_output=True, text=True, timeout=60, check=False, env=_clean_env(),
    )


def wrap_dir(home: Path) -> Path:
    return home / ".local" / "state" / "hw-run" / "wrap"


def outcome_path(home: Path, job: str) -> Path:
    return wrap_dir(home) / (job + ".outcome.json")


def make_job(jobs: Path, name: str, result: dict, *, request: dict | None = None) -> Path:
    job = jobs / name
    job.mkdir(parents=True)
    (job / "status.json").write_text(json.dumps({"state": "done", "rc": 0}), encoding="utf-8")
    (job / "result.json").write_text(json.dumps(result), encoding="utf-8")
    if request is not None:
        (job / "request.json").write_text(json.dumps(request), encoding="utf-8")
    return job


def degraded_result(job: str) -> dict:
    return {"job_id": job, "status": "ok", "rc": 0, "answer": "   ", "agent": "a1"}


def limit_result(job: str) -> dict:
    return {"job_id": job, "status": "failed", "rc": 1, "reason": "rate limit",
            "answer": "готово", "agent": "a1"}


def ok_result(job: str) -> dict:
    return {"job_id": job, "status": "ok", "rc": 0, "answer": "готово", "agent": "a1"}


def test_record_uses_job_owner_before_ambient_session(home, roster, jobs, monkeypatch):
    monkeypatch.delenv('CLAUDE_CODE_SESSION_ID', raising=False)
    monkeypatch.delenv('HW_RUN_OWNER', raising=False)
    monkeypatch.setenv('ANTIGRAVITY_CONVERSATION_ID', 'ambient')
    job = 'job-20260101T000001-aaaaaa'
    make_job(jobs, job, limit_result(job), request={'agent': 'a1', 'owner': 'codex:delegated'})
    p = run_state('record', job)
    assert p.returncode == 0, p.stderr + p.stdout
    assert json.loads(p.stdout)['streak'] == 1
    assert json.loads(outcome_path(home, job).read_text())['owner'] == 'codex:delegated'
    assert json.loads(run_state('health').stdout)['series'] == []
    monkeypatch.setenv('HW_RUN_OWNER', 'codex:delegated')
    assert json.loads(run_state('health').stdout)['series'][0]['streak'] == 1


# --- record: запись исхода --------------------------------------------------------


def test_aws_key_between_underscores_in_record_and_health(home: Path, roster: Path, jobs: Path) -> None:
    key = "AK" + "IA" + "A" * 16
    job = "job-20260101T000001-aaaaaa"
    make_job(jobs, job, degraded_result(job), request={"agent": "a1", "resolved_model_id": "cache_" + key + "_demo"})
    for args in (("record", job), ("health",)):
        done = run_state(*args)
        assert done.returncode == 0
        assert key not in done.stdout
        assert "[скрыто]" in done.stdout


@pytest.mark.parametrize("amount", ["999999999999", "9" * 31])
def test_record_limit_overflow_keeps_category_without_until(
    home: Path, roster: Path, jobs: Path, amount: str,
) -> None:
    name = "job-20260101T000001-aaaaaa"
    result = limit_result(name)
    result["reason"] = f"rate limit retry in {amount} days"
    make_job(jobs, name, result)
    done = run_state("record", name)
    assert done.returncode == 0, done.stdout + done.stderr
    out = json.loads(done.stdout)
    assert out["category"] == "limit_unknown" and out["until"] is None
    saved = json.loads(outcome_path(home, name).read_text())
    assert saved["category"] == out["category"] and saved["until"] is None


def test_record_writes_outcome_once(home: Path, roster: Path, jobs: Path) -> None:
    name = "job-20260101T000001-aaaaaa"
    make_job(jobs, name, ok_result(name),
             request={"agent": "a1", "resolved_model_id": "m1",
                      "task_mode": "implementation"})
    done = run_state("record", name)
    assert done.returncode == 0, done.stdout + done.stderr
    out = json.loads(done.stdout)
    assert out["agent"] == "a1" and out["model"] == "m1"
    assert out["category"] == "ok" and out["streak"] == 0
    assert out["detail"] is None and out["until"] is None and out["at"]

    path = outcome_path(home, name)
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    recorded = json.loads(path.read_text(encoding="utf-8"))
    assert recorded["claude_session_id"] == "testsess"
    assert recorded["category"] == "ok"

    # повторный record того же задания возвращает записанное, без ошибки
    (jobs / name / "result.json").unlink()  # файлы задания больше не нужны
    again = run_state("record", name)
    assert again.returncode == 0, again.stdout + again.stderr
    assert json.loads(again.stdout)["category"] == "ok"
    assert json.loads(again.stdout)["agent"] == "a1"


def test_cancelled_preserves_streak_without_hint(home: Path, roster: Path, jobs: Path) -> None:
    names = [f"job-20260101T00000{i}-aaaaaa" for i in range(1, 7)]
    results = [ok_result(names[0]),
               {"job_id": names[1], "status": "failed", "reason": "cancelled", "rc": 1, "agent": "a1"},
               degraded_result(names[2]), degraded_result(names[3]),
               {"job_id": names[4], "status": "failed", "reason": "cancelled", "rc": 1, "agent": "a1"},
               degraded_result(names[5])]
    for name, result in zip(names, results):
        make_job(jobs, name, result, request={"agent": "a1", "task_type": "code"})
        out = json.loads(run_state("record", name).stdout)
        if name == names[1]:
            assert out["category"] == "cancelled" and out["streak"] == 0
        if name == names[2]:
            assert out["streak"] == 1
        if name == names[4]:
            assert out["category"] == "cancelled" and out["streak"] == 2
            assert "подсказка" not in out
            row = json.loads(run_state("health").stdout)["series"][0]
            assert row["category"] == "cancelled" and row["streak"] == 2
            assert "подсказка" not in row
        if name == names[5]:
            assert out["streak"] == 3


def test_record_streak_health_hint_and_reset(home: Path, roster: Path, jobs: Path) -> None:
    first = "job-20260101T000001-aaaaaa"
    second = "job-20260101T000002-bbbbbb"
    third = "job-20260101T000003-cccccc"
    make_job(jobs, first, degraded_result(first),
             request={"agent": "a1", "task_type": "code"})
    make_job(jobs, second, degraded_result(second),
             request={"agent": "a1", "task_type": "code"})

    one = json.loads(run_state("record", first).stdout)
    assert one["streak"] == 1
    assert "подсказка" not in one

    two = run_state("record", second)
    out = json.loads(two.stdout)
    assert out["streak"] == 2
    assert out["подсказка"] == "смени пару: hw-run suggest --task-type code --returns 2"

    health = json.loads(run_state("health").stdout)
    assert health["window_hours"] == 24
    assert health["series"][0]["agent"] == "a1"
    assert health["series"][0]["streak"] == 2
    assert health["series"][0]["category"] == "degraded"
    assert health["series"][0]["подсказка"].startswith("смени пару: hw-run suggest --task-type code")

    make_job(jobs, third, ok_result(third))
    assert json.loads(run_state("record", third).stdout)["streak"] == 0
    health = json.loads(run_state("health").stdout)
    assert health["series"][0]["streak"] == 0
    assert "подсказка" not in health["series"][0]


def test_hint_uses_task_type_from_request_as_is(home: Path, roster: Path, jobs: Path) -> None:
    """C6: тип для подсказки — поле task_type из request.json как есть; check
    подсказывается и в implementation, и в review."""
    first = "job-20260101T000004-dddddd"
    make_job(jobs, first, degraded_result(first),
             request={"agent": "a1", "task_mode": "implementation", "task_type": "check"})
    second = "job-20260101T000005-eeeeee"
    make_job(jobs, second, degraded_result(second),
             request={"agent": "a1", "task_mode": "implementation", "task_type": "check"})
    review_third = "job-20260101T000056-aaaaaa"
    make_job(jobs, review_third,
             {"job_id": review_third, "status": "ok", "rc": 0, "answer": "   ",
              "agent": "a2"},
             request={"agent": "a2", "task_mode": "review", "task_type": "check"})
    review_fourth = "job-20260101T000057-bbbbbb"
    make_job(jobs, review_fourth,
             {"job_id": review_fourth, "status": "ok", "rc": 0, "answer": "   ",
              "agent": "a2"},
             request={"agent": "a2", "task_mode": "review", "task_type": "check"})
    one = json.loads(run_state("record", first).stdout)
    assert one["streak"] == 1
    assert "подсказка" not in one
    out = json.loads(run_state("record", second).stdout)
    assert out["подсказка"] == "смени пару: hw-run suggest --task-type check --returns 2"
    assert json.loads(run_state("record", review_third).stdout)["streak"] == 1
    out = json.loads(run_state("record", review_fourth).stdout)
    assert out["подсказка"] == "смени пару: hw-run suggest --task-type check --returns 2"


def test_hint_absent_without_valid_task_type(home: Path, roster: Path, jobs: Path) -> None:
    """C6: нет валидного task_type — подсказки нет вовсе, не подставляется code."""
    first = "job-20260101T000006-ffffff"
    second = "job-20260101T000007-aaaaaa"
    make_job(jobs, first, degraded_result(first))
    make_job(jobs, second, degraded_result(second),
             request={"agent": "a1", "task_mode": "review", "task_type": "unknown-kind"})
    assert run_state("record", first).returncode == 0
    out = json.loads(run_state("record", second).stdout)
    assert out["streak"] == 2
    assert "подсказка" not in out
    health = json.loads(run_state("health").stdout)
    assert "подсказка" not in health["series"][0]


def test_record_tracks_pairs_independently(home: Path, roster: Path, jobs: Path) -> None:
    bad = "job-20260101T000006-ffffff"
    make_job(jobs, bad, {"job_id": bad, "status": "failed", "rc": 1,
                         "reason": "rate limit", "answer": "готово", "agent": "a2"})
    make_job(jobs, "job-20260101T000007-aaaaaa", degraded_result("job-20260101T000007-aaaaaa"))
    assert run_state("record", bad).returncode == 0
    assert run_state("record", "job-20260101T000007-aaaaaa").returncode == 0
    health = json.loads(run_state("health").stdout)
    rows = {row["agent"]: row for row in health["series"]}
    assert rows["a1"]["streak"] == 1
    assert rows["a2"]["streak"] == 1  # чужой исход не портит серию другой пары
    assert rows["a2"]["category"] == "limit_unknown"


# --- record: проверка агента и границ ---------------------------------------------


def test_record_refuses_unsafe_or_unknown_agent(home: Path, roster: Path, jobs: Path) -> None:
    unsafe = "job-20260101T000008-bbbbbb"
    make_job(jobs, unsafe, {"status": "ok", "rc": 0, "answer": "готово",
                            "agent": "a1; printf X; #"})
    done = run_state("record", unsafe)
    assert done.returncode == 2
    assert "printf" not in done.stdout + done.stderr  # ввод не отражается
    assert not outcome_path(home, unsafe).exists()

    stranger = "job-20260101T000009-cccccc"
    make_job(jobs, stranger, {"status": "ok", "rc": 0, "answer": "готово",
                              "agent": "ghost"})
    assert run_state("record", stranger).returncode == 2
    assert not outcome_path(home, stranger).exists()

    nobody = "job-20260101T000010-dddddd"
    make_job(jobs, nobody, {"status": "ok", "rc": 0, "answer": "готово"})
    assert run_state("record", nobody).returncode == 2
    assert not outcome_path(home, nobody).exists()


def test_record_runner_gone_uses_request_agent(home: Path, roster: Path, jobs: Path) -> None:
    name = "job-20260101T000011-eeeeee"
    job = make_job(jobs, name, {"status": "failed", "reason": "runner_gone", "answer": ""})
    (job / "request.json").write_text(json.dumps({"agent": "a2", "task_mode": "implementation"}))
    result = run_state("record", name)
    assert result.returncode == 0
    out = json.loads(result.stdout)
    assert out["category"] == "launch_error" and out["agent"] == "a2"


def test_record_bad_job_id_exits_2(home: Path, roster: Path) -> None:
    done = run_state("record", "FAKE_TOKEN=fictional")
    assert done.returncode == 2
    assert "fictional" not in done.stdout + done.stderr


def test_record_output_redacts_secrets(home: Path, roster: Path, jobs: Path) -> None:
    name = "job-20260101T000012-ffffff"
    make_job(jobs, name, {"job_id": name, "status": "failed", "rc": 1,
                          "reason": "rate limit",
                          "answer": "FAKE_TOKEN=fictional, login https://alice:demo@example.invalid",
                          "agent": "a1"})
    done = run_state("record", name)
    assert done.returncode == 0, done.stderr
    assert "fictional" not in done.stdout + done.stderr
    assert "alice:demo" not in done.stdout + done.stderr
    health = run_state("health")
    assert "fictional" not in health.stdout + health.stderr
    assert "alice:demo" not in health.stdout + health.stderr


# --- record: серия без гонки (находка Codex 4) ------------------------------------


def test_parallel_records_do_not_lose_failure(home: Path, roster: Path, jobs: Path) -> None:
    """Два record параллельно (потоки, барьер): отдельный файл исхода на задание —
    health видит обе неудачи, серия 2."""
    first = "job-20260101T000041-aaaaaa"
    second = "job-20260101T000042-bbbbbb"
    make_job(jobs, first, degraded_result(first))
    make_job(jobs, second, degraded_result(second))
    barrier = threading.Barrier(2)

    def run(job: str) -> subprocess.CompletedProcess[str]:
        barrier.wait()
        return run_state("record", job)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, (first, second)))
    for done in results:
        assert done.returncode == 0, done.stdout + done.stderr
    assert outcome_path(home, first).is_file()
    assert outcome_path(home, second).is_file()
    health = json.loads(run_state("health").stdout)
    assert health["series"][0]["streak"] == 2  # обе неудачи в серии


def test_parallel_records_of_same_job_read_ready_file(
    home: Path, roster: Path, jobs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C5: два record одного задания параллельно — публикация через os.link:
    проигравший читает готовый файл, а не пустой. Чередование «читаю, пока другой
    держит файл открытым» воспроизведено детерминированно: первая запись держит
    файл открытым 0,3 с. Временные файлы убраны."""
    state = load_state_module()
    name = "job-20260101T000043-cccccc"
    make_job(jobs, name, degraded_result(name),
             request={"agent": "a1", "resolved_model_id": "m1"})
    real_dump = json.dump
    first_write = threading.Event()

    def slow_dump(obj, stream, **kwargs):
        if not first_write.is_set():
            first_write.set()
            time.sleep(0.3)  # на диске пока пусто, второй читает именно сейчас
        return real_dump(obj, stream, **kwargs)

    monkeypatch.setattr(state.json, "dump", slow_dump)
    workers = 2
    barrier = threading.Barrier(workers)
    codes: list[int] = []
    guard = threading.Lock()

    def run(_: int) -> None:
        barrier.wait()
        code = state.main(["record", name])
        with guard:
            codes.append(code)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(run, range(workers)))
    assert sorted(codes) == [0, 0]
    recorded = json.loads(outcome_path(home, name).read_text(encoding="utf-8"))
    assert recorded["agent"] == "a1" and recorded["category"] == "degraded"
    assert not list(wrap_dir(home).glob(".outcome-*"))  # временные файлы убраны


def test_repeat_record_validates_agent_format_from_saved_file(home: Path, roster: Path) -> None:
    """Повторный record отдаёт agent из сохранённого файла только после той же
    проверки формата; не прошедший — null (как и model)."""
    wrap = wrap_dir(home)
    wrap.mkdir(parents=True)
    (wrap / "job-20260101T000044-dddddd.outcome.json").write_text(json.dumps({
        "agent": "BAD agent", "model": "m1; rm -rf", "category": "degraded",
        "detail": "empty", "until": None,
        "at": datetime.now().isoformat(timespec="seconds"),
        "claude_session_id": "testsess"}), encoding="utf-8")
    done = run_state("record", "job-20260101T000044-dddddd")
    assert done.returncode == 0, done.stdout + done.stderr
    out = json.loads(done.stdout)
    assert out["agent"] is None and out["model"] is None
    assert out["category"] == "degraded" and out["streak"] == 0


def test_streak_window_is_24_hours_for_record_and_health(home: Path, roster: Path,
                                                         jobs: Path) -> None:
    """Серия у record и health считается одинаково: только своя сессия, окно
    24 часа. Неудача 25 часов назад в серию не входит."""
    wrap = wrap_dir(home)
    wrap.mkdir(parents=True)
    old_at = (datetime.now() - timedelta(hours=25)).isoformat(timespec="seconds")
    (wrap / "job-20251230T000000-aaaaaa.outcome.json").write_text(json.dumps({
        "agent": "a1", "model": "m1", "category": "degraded", "detail": "empty",
        "until": None, "at": old_at, "claude_session_id": "testsess"}), encoding="utf-8")
    name = "job-20260101T000045-eeeeee"
    make_job(jobs, name, degraded_result(name),
             request={"agent": "a1", "resolved_model_id": "m1"})
    out = json.loads(run_state("record", name).stdout)
    assert out["streak"] == 1  # старая неудача за окном
    health = json.loads(run_state("health").stdout)
    assert health["series"][0]["streak"] == 1


# --- health: окно 24 часа и лимиты ------------------------------------------------


@pytest.mark.parametrize("agent", ["BAD agent", "a1\n", "a" * 65, None, 1, [], {}])
def test_health_skips_invalid_agent_in_series_and_limits(home: Path, agent: object) -> None:
    wrap = wrap_dir(home)
    wrap.mkdir(parents=True)
    for job, value in (("job-20260101T000001-aaaaaa", agent),
                       ("job-20260101T000002-aaaaaa", "a1")):
        outcome_path(home, job).write_text(json.dumps({
            "agent": value, "model": "m1", "category": "limit_unknown",
            "at": datetime.now().isoformat(), "claude_session_id": "testsess",
        }))
    done = run_state("health")
    assert done.returncode == 0, done.stdout + done.stderr
    out = json.loads(done.stdout)
    for key in ("series", "machine_limits"):
        assert [row["agent"] for row in out[key]] == ["a1"]


@pytest.mark.parametrize("model", ["BAD model", "m1\n", "m" * 65, 1, [], {}])
def test_health_skips_invalid_model_in_series_and_limits(home: Path, model: object) -> None:
    wrap_dir(home).mkdir(parents=True)
    for job, value in (("job-20260101T000001-aaaaaa", model),
                       ("job-20260101T000002-aaaaaa", "m1")):
        outcome_path(home, job).write_text(json.dumps({
            "agent": "a1", "model": value, "category": "limit_unknown",
            "at": datetime.now().isoformat(), "claude_session_id": "testsess",
        }))
    done = run_state("health")
    assert done.returncode == 0, done.stdout + done.stderr
    out = json.loads(done.stdout)
    for key in ("series", "machine_limits"):
        assert [row["model"] for row in out[key]] == ["m1"]


def test_record_and_health_follow_agy_session(home: Path, roster: Path, jobs: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """Сессия AGY без CLAUDE_CODE_SESSION_ID: исход несёт owner/session_id, серия и
    health считаются (раньше без переменной Claude серия была пустой)."""
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-1")
    first, second = "job-20260101T000001-aaaaaa", "job-20260101T000002-bbbbbb"
    for name in (first, second):
        make_job(jobs, name, degraded_result(name), request={"agent": "a1", "task_type": "code"})
    assert json.loads(run_state("record", first).stdout)["streak"] == 1
    saved = json.loads(outcome_path(home, first).read_text(encoding="utf-8"))
    assert (saved["owner"], saved["session_id"], saved["claude_session_id"]) == ("agy:conv-1", "conv-1", None)
    two = json.loads(run_state("record", second).stdout)
    assert two["streak"] == 2 and two["подсказка"].startswith("смени пару: hw-run suggest")
    health = json.loads(run_state("health").stdout)
    assert [(row["agent"], row["streak"]) for row in health["series"]] == [("a1", 2)]


def test_series_keep_shells_apart_and_read_legacy_outcomes(home: Path, roster: Path,
                                                           jobs: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Исход другой оболочки в серию не входит; старый исход с одним claude_session_id
    читается как claude:<id> и остаётся в серии сессии Claude."""
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-1")
    agy = "job-20260101T000001-aaaaaa"
    make_job(jobs, agy, degraded_result(agy), request={"agent": "a1"})
    assert json.loads(run_state("record", agy).stdout)["streak"] == 1

    legacy = "job-20260101T000002-bbbbbb"
    wrap_dir(home).mkdir(parents=True, exist_ok=True)
    outcome_path(home, legacy).write_text(json.dumps({
        "agent": "a1", "model": None, "category": "degraded", "detail": "empty", "until": None,
        "at": datetime.now().isoformat(), "claude_session_id": "testsess"}), encoding="utf-8")

    def streaks() -> list[int]:
        return [row["streak"] for row in json.loads(run_state("health").stdout)["series"]]

    assert streaks() == [1]  # AGY: только свой исход
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "testsess")
    assert streaks() == [1]  # Claude: старая запись, без исхода AGY


def test_health_without_session_has_no_series_but_keeps_limits(home: Path, roster: Path,
                                                               jobs: Path, monkeypatch) -> None:
    for variable in ("CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID",
                     "CODEX_SESSION_ID", "ORCA_AGENT_SESSION_ID"):  # ни одной оболочки
        monkeypatch.delenv(variable, raising=False)
    name = "job-20260101T000001-aaaaaa"
    make_job(jobs, name, limit_result(name), request={"agent": "a1", "resolved_model_id": "m1"})
    assert run_state("record", name).returncode == 0
    health = json.loads(run_state("health").stdout)
    assert health["series"] == []
    assert len(health["machine_limits"]) == 1


def test_long_model_survives_record_and_health(home: Path, roster: Path, jobs: Path) -> None:
    name = "job-20260101T000001-aaaaaa"
    model = "fictional-model-" + "a" * 30
    make_job(jobs, name, limit_result(name), request={"agent": "a1", "resolved_model_id": model})
    record = json.loads(run_state("record", name).stdout)
    health = json.loads(run_state("health").stdout)
    assert record["model"] == model
    assert health["series"][0]["model"] == model
    assert health["machine_limits"][0]["model"] == model


def test_health_limit_is_machine_wide_with_since_and_until(
    home: Path, roster: Path, jobs: Path
) -> None:
    name = "job-20260101T000013-aaaaaa"
    make_job(jobs, name, limit_result(name),
             request={"agent": "a1", "resolved_model_id": "m1"})
    done = run_state("record", name)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["category"].startswith("limit_")

    health = json.loads(run_state("health").stdout)
    assert health["machine_limits"], "лимит виден в machine_limits"
    row = health["machine_limits"][0]
    assert row["job_id"] == name
    assert row["category"].startswith("limit_")
    assert row["since"] == out["at"]
    assert row["agent"] == "a1"
    assert health["series"][0]["streak"] == 1


def test_health_sees_reason_limit_as_machine_limit(
    home: Path, roster: Path, jobs: Path
) -> None:
    """reason=limit из hw_run.py (метка LIMIT_RE без окна) — тоже лимит:
    classify даёт limit_unknown, health видит его в machine_limits."""
    name = "job-20260101T000016-aaaaaa"
    make_job(jobs, name,
             {"job_id": name, "status": "failed", "rc": 1, "reason": "limit",
              "answer": "", "agent": "a1"},
             request={"agent": "a1", "resolved_model_id": "m1"})
    record = json.loads(run_state("record", name).stdout)
    assert record["category"] == "limit_unknown"
    health = json.loads(run_state("health").stdout)
    limits = health["machine_limits"]
    assert [row["job_id"] for row in limits] == [name]
    assert limits[0]["category"].startswith("limit_")


def test_health_skips_outcomes_older_than_window(home: Path, roster: Path) -> None:
    wrap = wrap_dir(home)
    wrap.mkdir(parents=True)
    old = wrap / "job-20251201T000000-aaaaaa.outcome.json"
    old.write_text(json.dumps({
        "agent": "a1", "model": "m1", "category": "degraded", "detail": "empty",
        "until": None, "at": "2025-12-01T00:00:00", "claude_session_id": "testsess",
    }), encoding="utf-8")
    health = json.loads(run_state("health").stdout)
    assert health["series"] == []
    assert health["machine_limits"] == []


def test_health_redacts_fields_of_series_and_limits(home: Path, roster: Path) -> None:
    wrap = wrap_dir(home)
    wrap.mkdir(parents=True)
    (wrap / "job-20260101T000014-bbbbbb.outcome.json").write_text(json.dumps({
        "agent": "a1", "model": "m1", "category": "limit_5h",
        "detail": "FAKE_TOKEN=fictional", "until": "2030-01-02T03:04:00",
        "at": datetime.now().isoformat(timespec="seconds"),
        "claude_session_id": "testsess",
    }), encoding="utf-8")
    done = run_state("health")
    assert done.returncode == 0
    assert "fictional" not in done.stdout + done.stderr
    health = json.loads(done.stdout)
    assert health["machine_limits"][0]["detail"] == "[скрыто]"


# --- границы окружения ------------------------------------------------------------


def test_missing_roster_record_exits_2(home: Path, jobs: Path,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    name = "job-20260101T000015-cccccc"
    make_job(jobs, name, ok_result(name))
    monkeypatch.setenv("PATH", "/nonexistent-bin")  # shutil.which ничего не найдёт
    monkeypatch.delenv("HW_RUN_ROSTER", raising=False)
    done = run_state("record", name)
    assert done.returncode == 2
    assert "roster" in done.stdout + done.stderr or "hw-run" in done.stdout + done.stderr
    assert not outcome_path(home, name).exists()


def test_health_foreign_degraded_not_in_series_but_limit_visible(
    home: Path, roster: Path
) -> None:
    """Чужой degraded не входит в серию своей сессии; чужой limit_* виден (лимит
    общий на подписку)."""
    wrap = wrap_dir(home)
    wrap.mkdir(parents=True)
    now = datetime.now().isoformat(timespec="seconds")
    (wrap / "job-20260101T000061-aaaaaa.outcome.json").write_text(json.dumps(
        {"agent": "a1", "model": "m1", "category": "degraded", "detail": "empty",
         "until": None, "at": now, "claude_session_id": "other"}), encoding="utf-8")
    (wrap / "job-20260101T000062-bbbbbb.outcome.json").write_text(json.dumps(
        {"agent": "a1", "model": "m1", "category": "ok", "detail": None,
         "until": None, "at": now, "claude_session_id": "testsess"}), encoding="utf-8")
    (wrap / "job-20260101T000063-cccccc.outcome.json").write_text(json.dumps(
        {"agent": "a1", "model": "m1", "category": "limit_5h", "detail": None,
         "until": "2030-01-02T03:04:00", "at": now, "claude_session_id": "other"}),
        encoding="utf-8")
    health = json.loads(run_state("health").stdout)
    assert health["series"][0]["streak"] == 0  # чужой degraded в серию не входит
    limits = health["machine_limits"]
    assert [row["job_id"] for row in limits] == ["job-20260101T000063-cccccc"]
    assert limits[0]["category"] == "limit_5h" and limits[0]["until"]


def test_health_never_mentions_removed_roles(home: Path, roster: Path) -> None:
    done = run_state("health")
    assert done.returncode == 0
    assert "roles" not in done.stdout  # лестница ролей удалена: осталась серия пар
