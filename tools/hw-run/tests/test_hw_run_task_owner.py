"""Задание hw-run знает свою задачу и владельца (план task-owner, решение А).

Проверки: флаги --task-id/--owner и порядок выбора владельца; отказ «задача уже у
другого владельца» и «папка занята идущим заданием» прямо в ядре (без плагина);
list --task и mine; answer_verdict из последней строки ответа. Идущие задания в
тестах — фейки с живым runner_pid этого процесса, настоящих агентов нет.
"""

import errno
import json
import os
import stat
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
import hw_redact  # noqa: E402
import hw_night  # noqa: E402
from test_hw_run import _pi_says, fake, plain_env, read  # noqa: E402, F401  (plain_env — fixture)
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)


# Переменные сессии оболочек — в порядке приоритета (тот же список, что в моторе плагина).
SESSION_VARS = ("CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID",
                "CODEX_SESSION_ID", "ORCA_AGENT_SESSION_ID")


@pytest.fixture
def no_owner_env(monkeypatch):
    """Ни HW_RUN_OWNER, ни переменной сессии ни одной оболочки: владелец не определим."""
    monkeypatch.delenv("HW_RUN_OWNER", raising=False)
    for name in SESSION_VARS:
        monkeypatch.delenv(name, raising=False)


def test_empty_owner_never_falls_back_to_environment(monkeypatch, no_owner_env):
    monkeypatch.setenv('HW_RUN_OWNER', 'codex:valid')
    with pytest.raises(hw_run.TaskOwnerRefused):
        hw_run._resolve_owner('')
    monkeypatch.setenv('HW_RUN_OWNER', '')
    monkeypatch.setenv('ANTIGRAVITY_CONVERSATION_ID', 'ambient')
    with pytest.raises(hw_run.TaskOwnerRefused):
        hw_run._resolve_owner(None)
    assert hw_redact._view._current_owner() is None


def running_job(jobs: Path, name: str, *, owner, task_id=None, mode="implementation", workdir):
    """Фейковое идущее задание: runner жив (этот процесс), квитанция с task/owner."""
    job = jobs / name
    jobs.mkdir(mode=0o700, parents=True, exist_ok=True)  # как hw-run: при umask 022 тоже приватно
    jobs.chmod(0o700)
    job.mkdir(mode=0o700, exist_ok=True)
    ticks = hw_run.start_ticks(os.getpid())
    (job / "status.json").write_text(
        json.dumps({
            "state": "running",
            "pid": os.getpid(), "pid_start": ticks,
            "runner_pid": os.getpid(), "runner_start": ticks,
            "task_id": task_id, "owner": owner,
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (job / "request.json").write_text(
        json.dumps({
            "agent": "glm-pi", "task_mode": mode, "workdir": str(workdir),
            "task_id": task_id, "owner": owner,
            "prompt": "СЕКРЕТНЫЙ_ПРОМПТ не должен попасть в отказ",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    return job


def job_dirs(jobs: Path) -> list[str]:
    return sorted(p.name for p in jobs.glob("job-*") if (p / "request.json").exists())


def test_private_directory_refuses_foreign_owner(tmp_path, monkeypatch):
    """Решение #445 сохраняется: чужой владелец — отказ без chmod (0755 и симлинк
    покрывает test_unsafe_existing_job_root_refused_without_chmod)."""
    directory = tmp_path / "owned"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(hw_run.os, "getuid", lambda: directory.stat().st_uid + 1)
    with pytest.raises(PermissionError) as exc:
        hw_run.private_directory(directory)
    assert exc.value.errno == errno.EACCES
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_task_runs_under_umask_022_with_readable_state_dir(plain_env, tmp_path):
    """umask 022 (CI, systemd --user): каталог состояния, созданный прочим кодом, — 0755;
    читать другим можно, писать нельзя — запуск проходит, замок на прежнем пути
    state/tasks.lock (тот же у старого и нового выпуска) и 0600, созданное hw-run — 0700."""
    fake(plain_env, "pi", _pi_says("ok"))
    state = hw_run.state_dir()
    previous = os.umask(0o022)
    try:
        state.mkdir(parents=True, exist_ok=True)
        state.chmod(0o755)
        lock = state / "tasks.lock"
        lock.touch()
        lock.chmod(0o644)
        assert hw_run.main(["task", "--agent", "glm-pi", "--task-id", "t-1",
                            "--owner", "alice:demo", "hi"]) == 0
    finally:
        os.umask(previous)
    jobs = tmp_path / "jobs"
    job = next(jobs.glob("job-*"))
    assert stat.S_IMODE(state.stat().st_mode) == 0o755  # не трогаем
    for directory in (jobs, job):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert not (state / "locks").exists()


@pytest.mark.parametrize("mode", [0o777, 0o775, 0o757])
def test_state_dir_writable_by_others_is_refused(plain_env, mode):
    """Группа или прочие могут писать в каталог состояния — посторонний мог бы подменить
    занятый замок; отказ без chmod, замок не создаётся."""
    fake(plain_env, "pi", _pi_says("ok"))
    state = hw_run.state_dir()
    state.mkdir(parents=True, exist_ok=True)
    state.chmod(mode)
    try:
        assert hw_run.main(["task", "--agent", "glm-pi", "--task-id", "t-1",
                            "--owner", "alice:demo", "hi"]) != 0
        assert stat.S_IMODE(state.stat().st_mode) == mode
        assert not (state / "tasks.lock").exists()
    finally:
        state.chmod(0o700)


def test_state_dir_symlink_or_foreign_is_refused(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir(mode=0o755)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(PermissionError):
        hw_run.owned_unwritable_directory(link)
    monkeypatch.setattr(hw_run.os, "getuid", lambda: real.stat().st_uid + 1)
    with pytest.raises(PermissionError):
        hw_run.owned_unwritable_directory(real)


def test_launch_failure_keeps_owner_and_task(plain_env, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HW_RUN_OWNER", "alice:demo")
    fake(plain_env, "pi", _pi_says("ok"))
    monkeypatch.setattr(hw_run, "_git_snapshot", lambda cwd: None)
    def fail(*args, **kwargs):
        raise OSError("launch failed")
    monkeypatch.setattr(hw_run.subprocess, "Popen", fail)
    assert hw_run.main(["task", "--agent", "glm-pi", "--task-id", "t-1",
                        "--task-mode", "implementation", "--workdir", str(tmp_path), "hi"]) == 1
    capsys.readouterr()
    job = next((tmp_path / "jobs").glob("job-*"))
    for name in ("status.json", "result.json"):
        data = read(job, name)
        assert data["task_id"] == "t-1" and data["owner"] == "alice:demo"
    assert hw_run.main(["list", "--task", "t-1"]) == 0
    jobs = json.loads(capsys.readouterr().out)["jobs"]
    assert len(jobs) == 1 and jobs[0]["mine"] is True


def test_second_owner_on_running_task_is_refused(plain_env, tmp_path, no_owner_env, capsys):
    """Тест 1: второй владелец, та же задача, другая папка → код 2, виден владелец первого."""
    fake(plain_env, "pi", _pi_says("ok"))
    first, second = tmp_path / "wt-a", tmp_path / "wt-b"
    first.mkdir()
    second.mkdir()
    running_job(tmp_path / "jobs", "job-first", owner="claude:one", task_id="feature-x", workdir=first)
    rc = hw_run.main([
        "task", "--agent", "glm-pi", "--task-id", "feature-x", "--owner", "claude:two",
        "--task-mode", "review", "--workdir", str(second), "hi",
    ])
    assert rc == 2
    out = capsys.readouterr().out
    assert out.strip().count("\n") == 0  # одна JSON-строка
    refusal = json.loads(out)
    assert refusal["error"] == "задача уже у другого владельца"
    assert refusal["job_id"] == "job-first"
    assert refusal["task_id"] == "feature-x"
    assert refusal["owner"] == "claude:one"  # владелец первого задания
    assert refusal["agent"] == "glm-pi"
    assert refusal["hint"].startswith("hw-run status job-first")
    assert "СЕКРЕТНЫЙ_ПРОМПТ" not in out  # промпт и env в отказ не попадают
    assert job_dirs(tmp_path / "jobs") == ["job-first"]  # задание не создано


def test_same_owner_same_task_passes(plain_env, tmp_path, no_owner_env):
    """Тест 2: тот же владелец проходит; task/owner в request, status и result."""
    fake(plain_env, "pi", _pi_says("ok"))
    first, second = tmp_path / "wt-a", tmp_path / "wt-b"
    first.mkdir()
    second.mkdir()
    running_job(tmp_path / "jobs", "job-first", owner="claude:one", task_id="feature-x", workdir=first)
    rc = hw_run.main([
        "task", "--agent", "glm-pi", "--task-id", "feature-x", "--owner", "claude:one",
        "--task-mode", "review", "--workdir", str(second), "hi",
    ])
    assert rc == 0
    made = [p for p in (tmp_path / "jobs").glob("job-*") if p.name != "job-first"]
    assert len(made) == 1
    request = read(made[0], "request.json")
    result = read(made[0], "result.json")
    status = read(made[0], "status.json")
    assert request["task_id"] == result["task_id"] == status["task_id"] == "feature-x"
    assert request["owner"] == result["owner"] == status["owner"] == "claude:one"


def test_recovered_result_carries_task_id_and_owner(plain_env, tmp_path, capsys):
    """Задание, чей runner умер, получает восстановленный result.json; в нём те же
    task_id и owner, что в status.json (ревью P2: раньше оба поля терялись)."""
    job = tmp_path / "jobs" / "job-lost-owner"
    job.mkdir(parents=True)
    (job / "status.json").write_text(json.dumps({
        "state": "running", "pid": 999999999, "runner_pid": 999999998,
        "task_id": "feature-x", "owner": "claude:one",
    }), encoding="utf-8")
    (job / "stderr.txt").write_text("boom\n", encoding="utf-8")
    assert hw_run.main(["result", job.name]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed" and out["reason"] == "process_gone"
    assert out["task_id"] == "feature-x" and out["owner"] == "claude:one"
    stored = json.loads((job / "result.json").read_text(encoding="utf-8"))
    assert stored["task_id"] == "feature-x" and stored["owner"] == "claude:one"
    # задание без задачи/владельца восстанавливается без новых ключей, как раньше
    old = tmp_path / "jobs" / "job-lost-plain"
    old.mkdir(parents=True)
    (old / "status.json").write_text(json.dumps({
        "state": "running", "pid": 999999999, "runner_pid": 999999998,
    }), encoding="utf-8")
    (old / "stderr.txt").write_text("boom\n", encoding="utf-8")
    assert hw_run.main(["result", old.name]) == 1
    plain = json.loads(capsys.readouterr().out)
    assert plain["status"] == "failed"
    assert "task_id" not in plain and "owner" not in plain


def test_cancelled_recovered_result_carries_task_id_and_owner(plain_env, tmp_path, capsys):
    job = tmp_path / "jobs" / "job-cancelled-owner"
    job.mkdir(parents=True)
    (job / "status.json").write_text(json.dumps({
        "state": "cancelled", "reason": "old_reason", "runner_pid": 999999998,
        "task_id": "t-1", "owner": "alice:demo",
    }), encoding="utf-8")
    assert hw_run.main(["result", job.name]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["task_id"] == "t-1"
    assert result["owner"] == "alice:demo"
    assert result["reason"] == "cancelled"
    assert read(job, "result.json") == result


def test_race_same_task_two_owners_one_winner(plain_env, tmp_path, no_owner_env):
    """Тест 3: два одновременных старта разных владельцев на одну задачу — ровно один проходит."""
    fake(plain_env, "pi", "sleep 1\n" + _pi_says("ok"))
    dir_a, dir_b = tmp_path / "wt-a", tmp_path / "wt-b"
    dir_a.mkdir()
    dir_b.mkdir()
    barrier = threading.Barrier(2)
    outcomes = {}

    def start(owner: str, workdir: Path) -> None:
        barrier.wait()
        try:
            outcomes[owner] = hw_run.run_task(
                "glm-pi", "hi", task_id="race-1", owner=owner, task_mode="review",
                workdir=workdir, timeout_s=30, start_timeout_s=10,
            )
        except hw_run.TaskOwnerRefused as exc:
            outcomes[owner] = exc.payload

    threads = [
        threading.Thread(target=start, args=("codex:a", dir_a)),
        threading.Thread(target=start, args=("codex:b", dir_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert len(outcomes) == 2
    winners = [r for r in outcomes.values() if isinstance(r, dict) and r.get("status") == "ok"]
    losers = [r for r in outcomes.values() if "error" in r]
    assert len(winners) == 1 and winners[0]["status"] == "ok"
    assert len(losers) == 1 and losers[0]["error"] == "задача уже у другого владельца"
    # папка задания создана ровно одна
    assert len(job_dirs(tmp_path / "jobs")) == 1


@pytest.mark.parametrize("bad_task_id", ["задача", "a" * 81, "с пробелом"])
def test_bad_task_id_refused_without_job_folder(plain_env, tmp_path, no_owner_env, capsys, bad_task_id):
    """Тест 4: неверный task-id — отказ, значение не повторяется, папки задания нет."""
    rc = hw_run.main(["task", "--agent", "glm-pi", "--task-id", bad_task_id, "hi"])
    assert rc == 2
    out = capsys.readouterr().out
    assert "error" in json.loads(out)
    assert bad_task_id not in out
    assert job_dirs(tmp_path / "jobs") == []


@pytest.mark.parametrize("bad_owner", ["Claude:one", "claude:", "claude:" + "x" * 65, "claude:x!"])
def test_bad_owner_refused(plain_env, tmp_path, no_owner_env, capsys, bad_owner):
    """Тест 4: неверный owner (и флагом, и через HW_RUN_OWNER) — отказ, папки нет."""
    rc = hw_run.main(["task", "--agent", "glm-pi", "--owner", bad_owner, "hi"])
    assert rc == 2
    out = capsys.readouterr().out
    assert "error" in json.loads(out)
    assert bad_owner not in out
    assert job_dirs(tmp_path / "jobs") == []


def test_bad_owner_env_refused(plain_env, tmp_path, no_owner_env, capsys, monkeypatch):
    monkeypatch.setenv("HW_RUN_OWNER", "NOT-VALID")
    rc = hw_run.main(["task", "--agent", "glm-pi", "hi"])
    assert rc == 2
    assert "error" in json.loads(capsys.readouterr().out)
    assert job_dirs(tmp_path / "jobs") == []


def test_task_id_without_owner_refused_with_hint(plain_env, tmp_path, no_owner_env, capsys):
    """Тест 5: --task-id без определимого владельца — отказ с подсказкой передать --owner."""
    rc = hw_run.main(["task", "--agent", "glm-pi", "--task-id", "solo-1", "hi"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert "error" in payload
    assert "--owner" in payload.get("hint", "")
    assert job_dirs(tmp_path / "jobs") == []


def test_owner_without_task_id_is_recorded(plain_env, tmp_path, no_owner_env, monkeypatch):
    """Без --task-id владелец всё равно записывается, если определим (для mine)."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess")
    fake(plain_env, "pi", _pi_says("ok"))
    rc = hw_run.main(["task", "--agent", "glm-pi", "--task-mode", "review", "--workdir", str(tmp_path), "hi"])
    assert rc == 0
    job = next(p for p in (tmp_path / "jobs").glob("job-*") if (p / "request.json").exists())
    assert read(job, "request.json")["owner"] == "claude:sess"
    assert read(job, "request.json")["task_id"] is None


@pytest.mark.parametrize(("variable", "value", "owner"), [
    ("CLAUDE_CODE_SESSION_ID", "sess", "claude:sess"),
    ("ANTIGRAVITY_CONVERSATION_ID", "conv", "agy:conv"),
    ("CODEX_THREAD_ID", "thread", "codex:thread"),
    ("CODEX_SESSION_ID", "sid", "codex:sid"),
    ("ORCA_AGENT_SESSION_ID", "run", "orca:run"),
])
def test_auto_owner_follows_the_shell(plain_env, tmp_path, no_owner_env, monkeypatch,
                                      variable, value, owner):
    """ADR 0005: тот же определитель владельца, что у плагина (tools/hw-run/wrap):
    задача, запущенная из AGY, Codex или Orca, тоже знает своего владельца."""
    monkeypatch.setenv(variable, value)
    assert hw_run._resolve_owner(None) == owner
    fake(plain_env, "pi", _pi_says("ok"))
    rc = hw_run.main(["task", "--agent", "glm-pi", "--task-mode", "review",
                      "--workdir", str(tmp_path), "hi"])
    assert rc == 0
    job = next(p for p in (tmp_path / "jobs").glob("job-*") if (p / "request.json").exists())
    assert read(job, "request.json")["owner"] == owner


def test_auto_owner_priority_and_malformed_value(no_owner_env, monkeypatch):
    """Внешний оркестратор раньше запущенного им CLI; значение мимо формата — владелец
    не определён, а не следующая по приоритету переменная."""
    for variable, value in zip(SESSION_VARS, ("c", "a", "t", "s", "o")):
        monkeypatch.setenv(variable, value)
    for variable, expected in zip(SESSION_VARS, ("claude:c", "agy:a", "codex:t", "codex:s", "orca:o")):
        assert hw_run._resolve_owner(None) == expected
        monkeypatch.delenv(variable)
    assert hw_run._resolve_owner(None) is None
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "bad/id!")
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "o")
    assert hw_run._resolve_owner(None) is None


def test_owner_undetermined_is_null(plain_env, tmp_path, no_owner_env):
    """Владелец не определим (нет флага, env, сессии) — в квитанции null, задание идёт."""
    fake(plain_env, "pi", _pi_says("ok"))
    rc = hw_run.main(["task", "--agent", "glm-pi", "--task-mode", "review", "--workdir", str(tmp_path), "hi"])
    assert rc == 0
    job = next(p for p in (tmp_path / "jobs").glob("job-*") if (p / "request.json").exists())
    assert read(job, "request.json")["owner"] is None
    assert read(job, "request.json")["task_id"] is None


def test_implementation_into_busy_folder_refused_two_reviews_allowed(plain_env, tmp_path, no_owner_env, capsys):
    """Тест 6: прямой вызов ядра без плагина: implementation в занятую папку — код 2;
    два review рядом — можно."""
    fake(plain_env, "pi", _pi_says("ok"))
    busy = tmp_path / "wt"
    busy.mkdir()
    running_job(tmp_path / "jobs", "job-holder", owner="codex:y", mode="implementation", workdir=busy)
    rc = hw_run.main([
        "task", "--agent", "glm-pi", "--task-mode", "implementation", "--workdir", str(busy), "hi",
    ])
    assert rc == 2
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["error"] == "папка занята идущим заданием"
    assert payload["job_id"] == "job-holder"
    assert payload["owner"] == "codex:y"
    assert payload["agent"] == "glm-pi"
    assert "СЕКРЕТНЫЙ_ПРОМПТ" not in out
    # review рядом с идущим implementation тоже отказ: implementation участвует хоть с одной стороны
    assert hw_run.main([
        "task", "--agent", "glm-pi", "--task-mode", "review", "--workdir", str(busy), "hi",
    ]) == 2
    # два review рядом — можно: в папке только review-держатели, новый review проходит
    calm = tmp_path / "wt-calm"
    calm.mkdir()
    review_holder = tmp_path / "jobs" / "job-review-holder"
    review_holder.mkdir()
    ticks = hw_run.start_ticks(os.getpid())
    (review_holder / "status.json").write_text(json.dumps({
        "state": "running", "pid": os.getpid(), "pid_start": ticks,
        "runner_pid": os.getpid(), "runner_start": ticks,
    }), encoding="utf-8")
    (review_holder / "request.json").write_text(json.dumps({
        "agent": "glm-pi", "task_mode": "review", "workdir": str(calm),
    }), encoding="utf-8")
    assert hw_run.main([
        "task", "--agent", "glm-pi", "--task-mode", "review", "--workdir", str(calm), "hi",
    ]) == 0


def test_list_task_filter_and_mine(plain_env, tmp_path, no_owner_env, monkeypatch, capsys):
    """Тест 7: HW_RUN_OWNER=codex:a видит mine=true у своего и false у задания claude:b."""
    monkeypatch.setenv("HW_RUN_OWNER", "codex:a")
    for name, owner, task in (
        ("job-mine", "codex:a", "t-shared"),
        ("job-other", "claude:b", "t-shared"),
        ("job-third", "codex:a", "t-other"),
    ):
        running_job(tmp_path / "jobs", name, owner=owner, task_id=task, workdir=tmp_path / name)
    assert hw_run.main(["list", "--task", "t-shared"]) == 0
    jobs = json.loads(capsys.readouterr().out)["jobs"]
    assert [j["job_id"] for j in jobs] == ["job-mine", "job-other"]
    for entry in jobs:
        assert entry["task_id"] == "t-shared" and entry["owner"] in ("codex:a", "claude:b")
    assert {j["job_id"]: j["mine"] for j in jobs} == {"job-mine": True, "job-other": False}
    # без фильтра видны все три
    assert hw_run.main(["list"]) == 0
    all_jobs = json.loads(capsys.readouterr().out)["jobs"]
    assert {j["job_id"]: j["mine"] for j in all_jobs} == {
        "job-mine": True, "job-other": False, "job-third": True,
    }


def test_list_without_owner_mine_is_false(plain_env, tmp_path, no_owner_env, capsys):
    running_job(tmp_path / "jobs", "job-x", owner="codex:a", task_id="t", workdir=tmp_path)
    assert hw_run.main(["list"]) == 0
    entry = json.loads(capsys.readouterr().out)["jobs"][0]
    assert entry["mine"] is False


def test_answer_verdict_from_last_line(plain_env, no_owner_env, monkeypatch):
    """Тест 8: вердикт — только последняя непустая строка ответа."""
    fake(plain_env, "pi", _pi_says("работа сделана\nВердикт: ВОЗВРАТ"))
    result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
    assert result["answer_verdict"] == "return"

    fake(plain_env, "pi", _pi_says("часть 1\nВердикт: ACCEPT\nитог без вердикта"))
    result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
    assert result["answer_verdict"] is None  # якорь в середине не считается
    assert "Вердикт: ACCEPT" in result["answer"]

    fake(plain_env, "pi", _pi_says("готово\nВердикт: ПРИНЯТО"))
    result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
    assert result["answer_verdict"] is None  # принимающее слово без ожидаемого SHA — не «accept» (#185, круг 5)

    fake(plain_env, "pi", _pi_says("готово, вердикта нет"))
    result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
    assert result["answer_verdict"] is None

    fake(plain_env, "pi", _pi_says("промежуточно Вердикт: ACCEPT"))
    result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
    assert result["answer_verdict"] is None  # не в начале строки — не якорь


def test_night_worker_argv_carries_task_and_owner():
    """Тест 10: штатная ветка ночного цикла передаёт задачу и владельца."""
    argv = hw_night.build_worker_argv(
        None, Path("/wt"), Path("/b.md"), remaining_s=3600,
        worker_agent="glm-pi", worker_model="glm-5.3-flash", worker_effort="max",
        task_id="night-20261101-2",
    )
    assert argv[argv.index("--task-id") + 1] == "night-20261101-2"
    assert argv[argv.index("--owner") + 1] == "night:hw-run"


def test_night_worker_cmd_branch_ignores_task_id():
    argv = hw_night.build_worker_argv(
        "my-worker --flag x", Path("/wt"), Path("/b"), remaining_s=100,
        worker_agent="a", worker_model="m", worker_effort="max", task_id="night-20261101-1",
    )
    assert argv == ["my-worker", "--flag", "x"]
