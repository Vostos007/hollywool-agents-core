"""Вид работы (--kind / work_kind) вместо одного `code`: квитанции, хранилище, разрез stats.

Офлайн: вымышленный roster, фейковый pi и временное хранилище оценок; сеть и реальные
CLI не запускаются (фикстуры env/fake_pi/scores_file — из test_hw_scores.py, схема
записей меняется только дополнением: новое поле work_kind, ключ и лестницы прежние).
"""

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_events  # noqa: E402
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
from test_hw_run import _pi_says, fake, plain_env, read  # noqa: E402, F401
from test_hw_run_premature import REFUSAL, fake_turns, git_repo, implementation  # noqa: E402
from test_hw_run_start_lock import _wait_starting_job  # noqa: E402
from test_hw_scores import env, fake_pi, scores_file  # noqa: E402, F401  (fake_pi: other test modules)


def test_task_help_displays_worker_share_limit(capsys):
    with pytest.raises(SystemExit) as result:
        hw_run.build_parser().parse_args(["task", "--help"])
    assert result.value.code == 0
    assert "10%" in capsys.readouterr().out


def _impl(tmp_path: Path) -> Path:
    workdir = tmp_path / "impl"
    workdir.mkdir()
    return workdir


def _review_pi(env) -> None:
    """Fake pi, называющий модель и уровень своего запуска. Задания в режиме review идут от
    terra-worker (роль reviewer): с решением владельца 30.11 воркер-only модель (glm-worker,
    glm-5.3-flash) режим review не запускает (hw_run._check_route); implementation — от glm-worker."""
    body = '''
    m=""; t=""; p=""
    for a in "$@"; do
      if [ "$p" = "--model" ]; then m="$a"; fi
      if [ "$p" = "--thinking" ]; then t="$a"; fi
      p="$a"
    done
    echo '{"type":"session","id":"s1"}'
    echo '{"type":"message_end","message":{"role":"assistant","model":"'$m'","thinkingLevel":"'$t'","content":[{"type":"text","text":"ok"}]}}'
    echo '{"type":"agent_end"}'
    '''
    path = env / "pi"
    path.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)


# --- вид работы доходит до квитанций и хранилища; тип выводится из вида -------------------------


def test_kind_lands_in_request_result_and_scores(env, tmp_path):
    """--kind пишется в request.json, result.json и запись оценок; task_type — из вида."""
    _review_pi(env)
    result = hw_run.run_task("glm-worker", "hi", timeout_s=10, start_timeout_s=5,
                             kind="bugfix", write=True, workdir=_impl(tmp_path))
    assert result["status"] == "ok"
    job = Path(result["job_dir"])
    request = json.loads((job / "request.json").read_text(encoding="utf-8"))
    assert request["work_kind"] == "bugfix"
    assert request["task_type"] == "code"  # worker-лестница: bugfix → code
    assert json.loads((job / "result.json").read_text(encoding="utf-8"))["work_kind"] == "bugfix"
    record = hw_scores.read_records()[0]
    assert record["work_kind"] == "bugfix"
    assert record["task_type"] == "code"


def test_old_task_type_is_accepted_and_shown_as_kind(env):
    """Старый --task-type работает как раньше (лестница large) и отображается видом работы."""
    _review_pi(env)
    result = hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5, task_type="large")
    assert result["status"] == "ok" and result["task_type"] == "large"
    request = json.loads((Path(result["job_dir"]) / "request.json").read_text(encoding="utf-8"))
    assert request["task_type"] == "large" and request["work_kind"] == "feature"
    record = hw_scores.read_records()[0]
    assert record["task_type"] == "large" and record["work_kind"] == "feature"


def test_kind_defaults_follow_the_old_type_rules(env, tmp_path):
    """Без --kind вид работы выводится из типа/режима: implementation → feature, review → review."""
    _review_pi(env)
    review = hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5)
    impl = hw_run.run_task("glm-worker", "hi", timeout_s=10, start_timeout_s=5,
                           write=True, workdir=_impl(tmp_path))
    assert review["status"] == "ok" and impl["status"] == "ok"
    records = hw_scores.read_records()
    assert [r["work_kind"] for r in records] == ["review", "feature"]
    assert [r["task_type"] for r in records] == ["review", "code"]  # прежнее поведение


def test_explicit_kind_and_type_together(env):
    """--kind и --task-type вместе: тип идёт в лестницу и оценки, вид — в журнал."""
    _review_pi(env)
    result = hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5,
                             kind="docs", task_type="large")
    assert result["status"] == "ok"
    record = hw_scores.read_records()[0]
    assert record["task_type"] == "large" and record["work_kind"] == "docs"


def test_unknown_kind_is_refused(env, capsys):
    """Чужой вид работы CLI не принимает без повтора значения (stderr пуст), ядро — тоже
    при программном вызове; в подсказке отказа перечислены допустимые виды."""
    assert hw_run.main(["task", "--agent", "glm-worker", "--kind", "huge", "hi"]) == 2
    captured = capsys.readouterr()
    assert "huge" not in captured.err and "huge" not in captured.out
    with pytest.raises(hw_run.HwRunError):
        hw_run.run_task("glm-worker", "hi", timeout_s=10, kind="huge")


# --- замечания ревью #662: вид работы не теряется на побочных путях -----------------------------


def test_kind_lands_in_events_log(env):
    """Успешный запуск с --kind: запись events.jsonl несёт вид работы, как квитанции."""
    _review_pi(env)
    result = hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5, kind="bugfix")
    assert result["status"] == "ok"
    path = hw_events.events_dir() / "events.jsonl"
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert records[-1]["work_kind"] == "bugfix"


def test_sandbox_refusal_record_keeps_the_explicit_kind(env, monkeypatch):
    """Отказ sandbox при запуске с --kind docs: запись отказа в хранилище оценок несёт
    docs, а не вид, выведенный из типа и режима (был feature)."""
    def refuse():
        raise hw_run.RouteRefusal("review refused (confinement: refused): no sandbox on host")

    monkeypatch.setattr(hw_run, "require_sandbox", refuse)
    with pytest.raises(hw_run.RouteRefusal):
        hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5, kind="docs")
    record = hw_scores.read_records()[0]
    assert record["status"] == "refused" and record["work_kind"] == "docs"


def test_cancel_before_start_receipt_keeps_the_kind(plain_env, tmp_path, monkeypatch):
    """Отмена в окне подготовки: итоговая квитанция cancelled несёт work_kind из запроса."""
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    release = threading.Event()

    def slow_prefix(tools, exe, cwd, job, extra=None, timings=None):  # noqa: E306
        release.wait(timeout=30)
        return []

    monkeypatch.setattr(hw_run, "bwrap_prefix", slow_prefix)
    fake(plain_env, "pi", _pi_says("ok"))
    work = tmp_path / "rev"
    work.mkdir()
    outcome = {}

    def review() -> None:
        outcome["result"] = hw_run.run_task("glm-pi", "hi", task_mode="review", workdir=work,
                                            timeout_s=30, start_timeout_s=10, kind="docs")

    thread = threading.Thread(target=review)
    thread.start()
    job = _wait_starting_job(tmp_path / "jobs")
    assert hw_run.cancel_job(job)["state"] == "cancelled"
    release.set()
    thread.join(timeout=60)
    assert not thread.is_alive()
    result = outcome["result"]
    assert result["status"] == "failed" and result["reason"] == "cancelled"
    assert result["work_kind"] == "docs"
    assert read(job, "result.json")["work_kind"] == "docs"


def test_popen_failure_receipt_keeps_the_kind(env, tmp_path, monkeypatch):
    """Сбой Popen: квитанция launch_error несёт work_kind, как и request.json."""
    def boom(*args, **kwargs):
        raise OSError(13, "no launch")

    monkeypatch.setattr(hw_run.subprocess, "Popen", boom)
    work = tmp_path / "impl"
    work.mkdir()
    result = hw_run.run_task("glm-worker", "hi", timeout_s=10, start_timeout_s=5,
                             write=True, workdir=work, kind="docs")
    assert result["reason"] == "launch_error"
    assert result["work_kind"] == "docs"
    receipt = json.loads((Path(result["job_dir"]) / "result.json").read_text(encoding="utf-8"))
    assert receipt["work_kind"] == "docs"


def test_runner_dies_after_starting_before_request_keeps_work_kind(plain_env, tmp_path):
    """Раннер погиб в окне «starting» до request.json: вид работы берётся из status.json."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    job = jobs / "job-starting-kind-only"
    job.mkdir(mode=0o700)
    dead = subprocess.Popen(["true"])
    dead.wait()
    (job / "status.json").write_text(json.dumps({
        "state": "starting", "reason": None,
        "runner_pid": dead.pid, "runner_start": hw_run.start_ticks(dead.pid),
        "work_kind": "bugfix",
        "task_id": "eco-1111", "owner": "test:unit", "started_at": time.time(),
    }), encoding="utf-8")
    result = hw_run.job_result(job)
    assert result["status"] == "failed" and result["reason"] == "runner_gone"
    assert result["work_kind"] == "bugfix"
    path = hw_events.events_dir() / "events.jsonl"
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert records[-1]["work_kind"] == "bugfix"


@pytest.mark.parametrize("request_body", ["null", "[]"], ids=["null", "array"])
def test_recovery_tolerates_non_object_request_json(plain_env, tmp_path, request_body):
    """Валидный JSON, но не объект в request.json: восстановление не падает, квитанция есть."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    job = jobs / f"job-bad-request-{request_body}"
    job.mkdir(mode=0o700)
    dead = subprocess.Popen(["true"])
    dead.wait()
    (job / "request.json").write_text(request_body, encoding="utf-8")
    (job / "status.json").write_text(json.dumps({
        "state": "starting", "reason": None,
        "runner_pid": dead.pid, "runner_start": hw_run.start_ticks(dead.pid),
        "work_kind": "docs",
        "task_id": "eco-2222", "owner": "test:unit", "started_at": time.time(),
    }), encoding="utf-8")
    result = hw_run.job_result(job)
    assert (job / "result.json").exists()
    assert result["status"] == "failed" and result["recovered"] is True
    assert result["work_kind"] == "docs"


def test_recovery_tolerates_deeply_nested_request_json(plain_env, tmp_path):
    """Глубокий JSON в request.json: восстановление пишет квитанцию, вид — из status.json."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    job = jobs / "job-deep-request"
    job.mkdir(mode=0o700)
    dead = subprocess.Popen(["true"])
    dead.wait()
    depth = 100_000
    (job / "request.json").write_text("[" * depth + "]" * depth, encoding="utf-8")
    (job / "status.json").write_text(json.dumps({
        "state": "starting", "reason": None,
        "runner_pid": dead.pid, "runner_start": hw_run.start_ticks(dead.pid),
        "work_kind": "docs",
        "task_id": "eco-3333", "owner": "test:unit", "started_at": time.time(),
    }), encoding="utf-8")
    result = hw_run.job_result(job)
    assert (job / "result.json").exists()
    assert result["status"] == "failed" and result["recovered"] is True
    assert result["work_kind"] == "docs"


def test_recovery_rejects_invalid_work_kind_in_request(plain_env, tmp_path):
    """Суррогат UTF-16 в request.json не попадает в квитанцию; резерв — status.json."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    job = jobs / "job-surrogate-kind"
    job.mkdir(mode=0o700)
    dead = subprocess.Popen(["true"])
    dead.wait()
    (job / "request.json").write_text('{"work_kind": "\\ud800"}', encoding="utf-8")
    (job / "status.json").write_text(json.dumps({
        "state": "starting", "reason": None,
        "runner_pid": dead.pid, "runner_start": hw_run.start_ticks(dead.pid),
        "work_kind": "bugfix",
        "task_id": "eco-4444", "owner": "test:unit", "started_at": time.time(),
    }), encoding="utf-8")
    result = hw_run.job_result(job)
    assert (job / "result.json").exists()
    assert result["work_kind"] == "bugfix"
    receipt = json.loads((job / "result.json").read_text(encoding="utf-8"))
    assert receipt["work_kind"] == "bugfix"


def test_recovery_after_running_keeps_work_kind_when_request_corrupt(plain_env, tmp_path):
    """После running повреждённый request.json: вид работы остаётся в status.json."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    job = jobs / "job-running-corrupt-request"
    job.mkdir(mode=0o700)
    depth = 100_000
    (job / "request.json").write_text("[" * depth + "]" * depth, encoding="utf-8")
    (job / "status.json").write_text(json.dumps({
        "state": "running", "pid": 999999999, "runner_pid": 999999998,
        "work_kind": "refactor",
        "task_id": "eco-5555", "owner": "test:unit", "started_at": time.time(),
    }), encoding="utf-8")
    result = hw_run.job_result(job)
    assert (job / "result.json").exists()
    assert result["status"] == "failed" and result["recovered"] is True
    assert result["work_kind"] == "refactor"


def test_runner_dying_in_retry_window_keeps_work_kind(plain_env, tmp_path, monkeypatch):
    """Раннер погиб в окне автоповтора при нечитаемом request.json: статус между попытками
    несёт вид работы первой попытки, восстановленная квитанция его сохраняет (ревью #662),
    а не теряет и не получает молчаливый вид по умолчанию."""
    repo = git_repo(tmp_path)
    state = tmp_path / "turns"
    fake_turns(plain_env, state, [_pi_says(REFUSAL)])  # каждая попытка — premature_finish
    between: dict = {}
    real_write_json = hw_run.write_json

    def track(path, data):
        if (Path(path).name == "status.json" and data.get("state") == "running"
                and data.get("attempts") and "kit" not in data):
            between.update(data)  # публикация статуса между попытками — та, при которой раннер гибнет
        return real_write_json(path, data)

    monkeypatch.setattr(hw_run, "write_json", track)
    result = implementation(plain_env, repo, kind="bugfix")
    assert result["status"] == "failed" and result["reason"] == "premature_finish"
    assert between.get("work_kind") == "bugfix"  # статус в окне повтора несёт вид работы
    # Точная обстановка гибели: тот же статус (личность раннера — мёртвый процесс), request.json
    # повреждён, корневого result.json нет (переехал в attempt-1).
    dead = subprocess.Popen(["true"])
    dead.wait()
    job = tmp_path / "jobs" / "job-retry-window-kind"
    job.mkdir(parents=True)
    (job / "request.json").write_text('{"work_kind": "bugfix"', encoding="utf-8")  # оборванный JSON
    (job / "status.json").write_text(json.dumps(
        {**between, "pid": 999999999, "pid_start": None,
         "runner_pid": dead.pid, "runner_start": hw_run.start_ticks(dead.pid)}), encoding="utf-8")
    recovered = hw_run.job_result(job)
    assert recovered["status"] == "failed" and recovered["recovered"] is True
    assert recovered["work_kind"] == "bugfix"


def test_running_status_preserves_declared_work_kind(env, monkeypatch):
    """Переход в running не сбрасывает work_kind, опубликованный в starting."""
    captured: list[dict] = []
    real_write_json = hw_run.write_json

    def track_write(path, data):
        if Path(path).name == "status.json" and data.get("state") == "running":
            captured.append(data)
        return real_write_json(path, data)

    monkeypatch.setattr(hw_run, "write_json", track_write)
    _review_pi(env)
    result = hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5, kind="infra")
    assert result["status"] == "ok" and result["work_kind"] == "infra"
    assert captured and captured[-1].get("work_kind") == "infra"


# --- вид работы в любом итоге: квитанция и событие берут его из request.json ---------------------


KIND = "docs"


def _last_event() -> dict:
    path = hw_events.events_dir() / "events.jsonl"
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return records[-1]


def _run(env, **kwargs) -> tuple[Path, dict]:
    _review_pi(env)
    result = hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5, kind=KIND, **kwargs)
    return Path(result["job_dir"]), result


def _success(env, tmp_path, monkeypatch):
    return _run(env)


def _launch_refusal(env, tmp_path, monkeypatch):
    """Отказ запуска после создания папки: открыть stdout.txt не удалось."""
    real = hw_run.private_file

    def refuse(path, **kwargs):
        if Path(path).name == "stdout.txt":
            raise OSError(13, "no write")
        return real(path, **kwargs)

    monkeypatch.setattr(hw_run, "private_file", refuse)
    return _run(env)


def _limit(env, tmp_path, monkeypatch):
    monkeypatch.setattr(hw_run, "classify", lambda *a, **k: {
        "status": "failed", "reason": "limit", "answer": ""})
    monkeypatch.setattr(hw_run.live_limits, "mark_result", lambda *a, **k: False)
    return _run(env)


def _limit_date_invalid(env, tmp_path, monkeypatch):
    monkeypatch.setattr(hw_run, "classify", lambda *a, **k: {
        "status": "failed", "reason": "limit", "limit_date_invalid": True, "answer": ""})
    monkeypatch.setattr(hw_run.live_limits, "mark_result", lambda *a, **k: False)
    return _run(env)


def _cancel(env, tmp_path, monkeypatch):
    real = hw_run.verify_runtime

    def cancel_inside(*args):
        hw_run.cancel_job(sorted(hw_run.jobs_root().glob("job-*"))[-1])
        return real(*args)

    monkeypatch.setattr(hw_run, "verify_runtime", cancel_inside)
    return _run(env)


def _popen_failure(env, tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError(13, "no launch")

    monkeypatch.setattr(hw_run.subprocess, "Popen", boom)
    return _run(env)


def _recovery(env, tmp_path, monkeypatch):
    """Раннер погиб после записи request.json: восстановленная квитанция берёт вид из запроса."""
    job = Path(os.environ["HW_RUN_JOBS"]) / "job-recovered-kind"
    job.mkdir(parents=True)
    (job / "request.json").write_text(json.dumps({"task_mode": "implementation", "work_kind": KIND}))
    (job / "status.json").write_text(json.dumps(
        {"state": "running", "pid": 999999999, "runner_pid": 999999998}))
    return job, hw_run.job_result(job)


@pytest.mark.parametrize(
    "scenario",
    [_success, _launch_refusal, _limit, _limit_date_invalid, _cancel, _popen_failure, _recovery],
    ids=lambda scenario: scenario.__name__.lstrip("_"),
)
def test_kind_reaches_every_final_receipt_and_event(scenario, env, tmp_path, monkeypatch):
    """Любой путь завершения: work_kind в итоговой квитанции и в итоговом событии равен
    заданному при запуске (для восстановления — записанному в request.json)."""
    job, result = scenario(env, tmp_path, monkeypatch)
    assert result["work_kind"] == KIND
    assert json.loads((job / "result.json").read_text(encoding="utf-8"))["work_kind"] == KIND
    assert _last_event()["work_kind"] == KIND


def test_limit_date_invalid_event_also_carries_the_kind(env, monkeypatch):
    """Отдельное событие limit_date_invalid — тот же вид работы, что и итог задания."""
    monkeypatch.setattr(hw_run, "classify", lambda *a, **k: {
        "status": "failed", "reason": "limit", "limit_date_invalid": True, "answer": ""})
    monkeypatch.setattr(hw_run.live_limits, "mark_result", lambda *a, **k: False)
    _run(env)
    path = hw_events.events_dir() / "events.jsonl"
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    invalid = [record for record in records if record.get("reason") == "limit_date_invalid"]
    assert invalid and invalid[-1]["work_kind"] == KIND


def test_unknown_kind_is_refused_before_prompt_read_and_cleanup(plain_env, monkeypatch, capsys):
    """Неверный --kind отказывает до чтения --prompt-file и до чистки старых записей."""
    calls: list[str] = []
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: calls.append("prune"))
    monkeypatch.setattr(hw_run, "read_prompt_file", lambda path: calls.append("prompt") or "hi")
    code = hw_run.main(["task", "--agent", "glm-pi", "--kind", "huge",
                        "--prompt-file", "no-such-prompt.md"])
    captured = capsys.readouterr()
    assert code == 2 and calls == []
    assert "huge" not in captured.out and "huge" not in captured.err


# --- соответствия видов и типов -----------------------------------------------------------------


def test_review_and_check_kinds_keep_their_ladder_type():
    """review/check остаются собой (роль reviewer), остальные виды идут по worker `code`."""
    assert hw_scores.task_type_of_kind("review") == "review"
    assert hw_scores.task_type_of_kind("check") == "check"
    for kind in ("bugfix", "feature", "refactor", "docs", "infra", "data", "chore", "research"):
        assert hw_scores.task_type_of_kind(kind) == "code"


def test_old_types_map_onto_work_kinds():
    """Старые типы отображаются в новые: code/large → feature, check/review → сами."""
    assert hw_scores.work_kind_of_type("code") == "feature"
    assert hw_scores.work_kind_of_type("large") == "feature"
    assert hw_scores.work_kind_of_type("check") == "check"
    assert hw_scores.work_kind_of_type("review") == "review"


# --- вердикт несёт вид работы задания -----------------------------------------------------------


def test_verdict_keeps_the_work_kind(env):
    """score берёт work_kind из квитанций; без него — выводит из типа задания."""
    job = Path(os.environ["HW_RUN_JOBS"]) / "kind-job"
    job.mkdir(parents=True)
    receipt = {"agent": "glm-worker", "model_key": "glm-5.3-flash", "effort": "high",
               "task_type": "code", "work_kind": "bugfix"}
    (job / "result.json").write_text(json.dumps(receipt))
    assert hw_scores.cmd_score("kind-job", "accept")["work_kind"] == "bugfix"
    record = hw_scores.read_records()[-1]
    assert record["kind"] == "verdict" and record["work_kind"] == "bugfix"


def test_verdict_derives_the_kind_from_an_old_receipt(env):
    """Квитанция без вида работы (старая): вердикт выводит вид из типа, поле не пустует."""
    job = Path(os.environ["HW_RUN_JOBS"]) / "old-kind-job"
    job.mkdir(parents=True)
    (job / "result.json").write_text(json.dumps(
        {"agent": "glm-worker", "model_key": "glm-5.3-flash", "effort": "high", "task_type": "code"}))
    assert hw_scores.cmd_score("old-kind-job", "accept")["work_kind"] == "feature"
    assert hw_scores.read_records()[-1]["work_kind"] == "feature"


def test_verdict_prefers_request_kind_over_corrupted_receipt(env):
    """Битый work_kind из result.json (не из hw_scores.WORK_KINDS) не перекрывает вид из
    request.json: вердикт несёт корректный вид из запроса, а не вид по умолчанию из типа
    (ревью #662)."""
    job = Path(os.environ["HW_RUN_JOBS"]) / "corrupt-kind-job"
    job.mkdir(parents=True)
    (job / "result.json").write_text(json.dumps(
        {"agent": "glm-worker", "model_key": "glm-5.3-flash", "effort": "high",
         "task_type": "code", "work_kind": "huge"}), encoding="utf-8")
    (job / "request.json").write_text(json.dumps({"work_kind": "bugfix"}), encoding="utf-8")
    assert hw_scores.cmd_score("corrupt-kind-job", "accept")["work_kind"] == "bugfix"
    record = hw_scores.read_records()[-1]
    assert record["kind"] == "verdict" and record["work_kind"] == "bugfix"


# --- stats: разрез по виду работы ---------------------------------------------------------------


def test_stats_cuts_by_work_kind(env):
    """stats показывает запуски по видам работы; старые записи без поля — «неизвестно»,
    малые выборки (меньше min_samples) помечены и в тексте, и в --json."""
    now = time.time()
    base = {"kind": "run", "agent": "glm-worker", "model": "glm-5.3-flash",
            "effort": "high", "task_type": "code", "status": "ok"}
    for kind, n in (("bugfix", 6), ("research", 2)):
        for _ in range(n):
            hw_scores.append_record({"ts": now, "work_kind": kind, **base})
    hw_scores.append_record({"ts": now, **base})  # старая запись: поля work_kind нет
    scoring = hw_scores.load_scoring(warn=lambda _m: None)
    data = hw_scores.compute_stats(hw_scores.read_records(), scoring)
    kinds = {item["kind"]: item for item in data["kinds"]}
    assert kinds["bugfix"]["runs"] == 6 and not kinds["bugfix"]["low_data"]
    assert kinds["research"]["runs"] == 2 and kinds["research"]["low_data"]
    assert kinds["unknown"]["runs"] == 1 and kinds["unknown"]["low_data"]
    text = hw_scores.render_stats(data)
    assert "запуски по видам работы:" in text
    assert "bugfix: 6" in text
    assert "research: 2 (мало данных)" in text
    assert "неизвестно: 1 (мало данных)" in text


def test_stats_without_kinds_keeps_the_old_text(env):
    """Пустое хранилище: блока видов нет, прежний текст не сломан."""
    scoring = hw_scores.load_scoring(warn=lambda _m: None)
    data = hw_scores.compute_stats(hw_scores.read_records(), scoring)
    assert data["kinds"] == []
    text = hw_scores.render_stats(data)
    assert "видам работы" not in text
    assert "оценок пока нет" in text
