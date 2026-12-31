"""Переходы status.json и блокировки старта:

Состояние  | Кто пишет                          | Замок                 | Кто читает
starting   | run_task при создании              | tasks_lock            | plugin, status, limits, board, report
running    | run_task после запуска агента      | tasks_lock + job_lock | status, list, limits, board, report
cancelled  | cancel_job                         | job_lock              | run_task, status, list, report
failed     | run_task при ошибке/завершении     | job_lock*             | status, list, report
lost       | job_status при смерти раннера      | job_lock              | status, list, busy, report
lost без request | восстановление, kill группы при pid | job_lock         | busy: только своя workdir; неизвестная не блокирует чужую

* До создания каталога задания общей записи ещё нет; ошибки в созданном задании
  сериализуются с отменой. Итоговые переходы выполнения тоже берут job_lock.

starting сохраняется для обнаружения подготовки. Если раннер умер до публикации pid,
возможен живой осиротевший агент: такой lost остаётся блокирующим до ручной проверки.
Плагин и прямые читатели status.json должны учитывать starting; list нормализует его.

Старт hw-run не отказывает соседу и не теряет задание плагина (дефекты 11.11).

Очередь на общий замок задач вместо отказа через 10 с; плагин ищет задание,
пока раннер жив, до отдельного потолка. Под замком задач — только проверка занятости
с mkdir и записью «starting», а после возврата замка — счёт слотов, запуск и
публикация running; долгая подготовка обзора (bwrap) идёт без замка: сосед в другой
папке стартует, не дожидаясь её (#704 запись 4); сбой после создания каталога задания
не оставляет его без status.json; слишком широкая рабочая папка отказывается сразу,
до замка, но папка внутри git-репозитория (включая репо с субмодулями) лимитом не
ограничена.

Круг 3 (возврат Codex по prev-rev): задание публикуется в «starting» сразу после
создания каталога — плагин привязывает его по runner_pid ещё во время подготовки;
читатели статуса видят живую подготовку как running с пометкой preparing, мёртвый
раннер — lost (runner_gone), отмена в окне подготовки побеждает, а _inside_git_repo
идёт по resolve() — симлинк в подпапку репозитория законен, а «..» в относительном
пути не снимает лимит вложенных репозиториев.
"""

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
from test_hw_run import _pi_says, fake, plain_env, read  # noqa: E402, F401  (plain_env — fixture)


def _nested_repos(root: Path, count: int, gitfile: bool = False) -> Path:
    """Рабочая папка с `count` вложенными git-репозиториями первого уровня: .git — каталог
    (клон) или файл (субмодуль/worktree)."""
    root.mkdir(parents=True, exist_ok=True)
    for n in range(count):
        sub = root / f"repo-{n:02d}"
        sub.mkdir()
        if gitfile:
            (sub / ".git").write_text(f"gitdir: ../.git/modules/repo-{n:02d}\n")
        else:
            (sub / ".git").mkdir()
    return root


def test_broad_workdir_refused_immediately_before_the_lock(plain_env, tmp_path):
    """Папка с россыпью вложенных репозиториев (сама — не репозиторий: так устроен общий
    каталог всех проектов) отказывается сразу: не ждёт общий замок (он занят другим
    держателем в тесте) и не создаёт каталог задания. И каталоги .git, и файлы .git
    субмодулей считаются одинаково."""
    for gitfile in (False, True):
        fake(plain_env, "pi", _pi_says("ok"))
        broad = _nested_repos(tmp_path / f"dev-{gitfile}", hw_run.WORKDIR_MAX_NESTED_REPOS + 1,
                              gitfile=gitfile)
        with hw_run.tasks_lock():  # держим замок: широкий каталог должен отказаться и без него
            with pytest.raises(hw_run.HwRunError) as exc:
                hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=broad,
                                timeout_s=10, start_timeout_s=5)
        # Отказ именно по ширине папки: попытка взять занятый замок дала бы «замок задач
        # занят», поэтому сообщение — состояние, доказывающее порядок проверок.
        assert "укажите worktree задачи или один репозиторий" in str(exc.value)
    jobs = tmp_path / "jobs"
    assert not jobs.exists() or not list(jobs.glob("job-*"))


def test_workdir_within_the_nested_repo_limit_still_runs(plain_env, tmp_path):
    """Граница лимита: несколько вложенных репозиториев (меньше лимита) — не отказ."""
    fake(plain_env, "pi", _pi_says("ok"))
    work = _nested_repos(tmp_path / "few", hw_run.WORKDIR_MAX_NESTED_REPOS)
    result = hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=work,
                             timeout_s=15, start_timeout_s=5)
    assert result["status"] == "ok"


def test_repo_with_submodules_inside_git_root_is_not_broad(plain_env, tmp_path):
    """Репозиторий с субмодулями (у субмодуля .git — файл) — законная рабочая папка,
    лимит вложенных репозиториев на неё не действует: свой git-корень перевешивает
    россыпь (возврат Codex, P2)."""
    fake(plain_env, "pi", _pi_says("ok"))
    root = tmp_path / "project"
    root.mkdir()
    (root / ".git").mkdir()  # git-корень самого проекта
    _nested_repos(root, hw_run.WORKDIR_MAX_NESTED_REPOS + 1, gitfile=True)  # 9 «субмодулей»
    result = hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=root,
                             timeout_s=15, start_timeout_s=5)
    assert result["status"] == "ok"


def test_subfolder_inside_a_repo_is_not_broad(plain_env, tmp_path):
    """Подпапка внутри репозитория — законная рабочая папка, даже если по соседству
    россыпь вложенных репозиториев: .git в родителе снимает лимит."""
    fake(plain_env, "pi", _pi_says("ok"))
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    _nested_repos(root, hw_run.WORKDIR_MAX_NESTED_REPOS + 1)  # соседняя россыпь выше лимита
    inner = root / "task"
    inner.mkdir()
    result = hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=inner,
                             timeout_s=15, start_timeout_s=5)
    assert result["status"] == "ok"


def test_two_back_to_back_starts_both_get_jobs(plain_env, tmp_path):
    """Два старта подряд без паузы: оба получают свой job_id (минимум задачи)."""
    fake(plain_env, "pi", _pi_says("ok"))
    dirs = {}
    for name in ("a", "b"):
        dirs[name] = tmp_path / name
        dirs[name].mkdir()
    results = [
        hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=dirs[name],
                        timeout_s=20, start_timeout_s=5)
        for name in ("a", "b")
    ]
    assert [r["status"] for r in results] == ["ok", "ok"]
    assert results[0]["job_id"] != results[1]["job_id"]


def test_slow_review_preparation_does_not_block_the_neighbor(plain_env, tmp_path, monkeypatch):
    """Долгая подготовка обзора (bwrap_prefix) идёт без общего замка задач: замок держит
    только проверку занятости с mkdir и записью «starting», после которой задание видно
    list_jobs/_busy_task_or_folder, — соседний старт в другой папке проходит, пока
    подготовка ещё ждёт (#704 запись 4). Обход дерева обзора при этом остаётся после
    очереди на замок: свежесть снимка (.env, сокеты — возврат Codex, P1) не теряется.
    На базе (замок на всю подготовку) сосед ждёт TASKS_LOCK_WAIT_S (в тесте 3 с) и
    получает «замок задач занят» — на prev-rev тест падает."""
    monkeypatch.setattr(hw_run, "TASKS_LOCK_WAIT_S", 3.0)
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    preparing = threading.Event()  # обзор вошёл в подготовку (замок уже отпущен)
    release = threading.Event()

    def slow_prefix(tools, exe, cwd, job, extra=None, timings=None):  # noqa: E306
        preparing.set()
        release.wait(timeout=30)  # подготовка не кончается, пока тест не отпустит её
        return []

    monkeypatch.setattr(hw_run, "bwrap_prefix", slow_prefix)
    fake(plain_env, "pi", _pi_says("ok"))
    review_dir = tmp_path / "rev"
    impl_dir = tmp_path / "impl"
    review_dir.mkdir()
    impl_dir.mkdir()
    outcomes = {}

    def review() -> None:
        outcomes["review"] = hw_run.run_task("glm-pi", "hi", task_mode="review",
                                             workdir=review_dir, timeout_s=30, start_timeout_s=10)

    def implementation() -> None:
        assert preparing.wait(timeout=30)  # сосед стартует, пока обзор ещё готовится
        try:
            outcomes["impl"] = hw_run.run_task("glm-pi", "hi", task_mode="implementation",
                                               workdir=impl_dir, timeout_s=30, start_timeout_s=10)
        except hw_run.HwRunError as exc:
            outcomes["impl"] = {"refused": str(exc)}
        finally:
            release.set()  # даже при отказе соседа обзор не ждёт таймаута подготовки

    threads = [threading.Thread(target=review), threading.Thread(target=implementation, name="neighbor")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    assert outcomes["review"]["status"] == "ok", outcomes["review"]
    assert outcomes["impl"].get("status") == "ok", outcomes["impl"]  # не «замок занят»
    job_dirs = sorted((tmp_path / "jobs").glob("job-*"))
    assert len(job_dirs) == 2  # оба старта получили свой каталог со статусом
    assert all((job / "status.json").exists() for job in job_dirs)


def test_two_reviews_in_different_folders_run_in_parallel(plain_env, tmp_path, monkeypatch):
    """Два review на одном SHA в разных папках идут параллельно (дефект 30.11): подготовка
    первого не отказывает и не задерживает второй старт — оба получают свой каталог задания
    и доводят задание до итога (по образцу test_slow_review_preparation_does_not_block_the_neighbor,
    но оба review)."""
    monkeypatch.setattr(hw_run, "TASKS_LOCK_WAIT_S", 3.0)
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    first_dir = tmp_path / "rev-a"
    second_dir = tmp_path / "rev-b"
    first_dir.mkdir()
    second_dir.mkdir()
    preparing = threading.Event()  # первый review вошёл в подготовку
    second_ready = threading.Event()  # второй вошёл в подготовку или завершился
    second_entered = threading.Event()  # второй действительно вошёл в подготовку
    releases = {first_dir.resolve(): threading.Event(), second_dir.resolve(): threading.Event()}

    def slow_prefix(tools, exe, cwd, job, extra=None, timings=None):  # noqa: E306
        path = Path(cwd).resolve()
        if path == first_dir.resolve():
            preparing.set()
        else:
            second_entered.set()
            second_ready.set()
        assert releases[path].wait(timeout=30)  # подготовка не кончается, пока тест не отпустит её
        return []

    monkeypatch.setattr(hw_run, "bwrap_prefix", slow_prefix)
    fake(plain_env, "pi", _pi_says("ok"))
    outcomes = {}

    def first() -> None:
        outcomes["first"] = hw_run.run_task("glm-pi", "hi", task_mode="review",
                                            workdir=first_dir, timeout_s=30, start_timeout_s=10)

    def second() -> None:
        assert preparing.wait(timeout=30)  # второй стартует, пока первый ещё готовится
        try:
            outcomes["second"] = hw_run.run_task("glm-pi", "hi", task_mode="review",
                                                 workdir=second_dir, timeout_s=30, start_timeout_s=10)
        except hw_run.HwRunError as exc:
            outcomes["second"] = {"refused": str(exc)}
        finally:
            second_ready.set()  # даже при отказе соседа подготовка не ждёт таймаута

    threads = [threading.Thread(target=first), threading.Thread(target=second, name="neighbor")]
    for thread in threads:
        thread.start()
    try:
        assert second_ready.wait(timeout=30)
    finally:
        for event in releases.values():
            event.set()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    assert second_entered.is_set()  # второй вошёл в подготовку, пока первый в ней (не обошёл её)
    assert outcomes["first"]["status"] == "ok", outcomes["first"]
    assert outcomes["second"].get("status") == "ok", outcomes["second"]  # не «замок занят» и не отказ
    job_dirs = sorted((tmp_path / "jobs").glob("job-*"))
    assert len(job_dirs) == 2  # оба review получили свой каталог задания


def test_account_change_retry_preparation_does_not_block_the_neighbor(plain_env, tmp_path, monkeypatch):
    """Повтор со сменой аккаунта (slot_wait, new_job=False) держит общий замок задач так же,
    как новый старт: замок в начале не берётся вовсе (проверки занятости у него нет), а
    долгая подготовка (bwrap_prefix) идёт без замка — новый старт в другой папке проходит,
    пока повтор ещё готовится (возврат 2 Codex по prev-rev). На prev-rev повтор берёт замок
    в начале подготовки: сосед ждёт TASKS_LOCK_WAIT_S (в тесте 3 с) и получает «замок задач
    занят» — на prev-rev тест падает."""
    monkeypatch.setattr(hw_run, "TASKS_LOCK_WAIT_S", 3.0)
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    fake(plain_env, "pi", _pi_says("ok"))
    retry_dir = tmp_path / "retry"
    neighbor_dir = tmp_path / "next"
    retry_dir.mkdir()
    neighbor_dir.mkdir()
    first = hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=retry_dir,
                            timeout_s=30, start_timeout_s=10)
    assert first["status"] == "ok", first
    job = Path(first["job_dir"])
    # Лестница сменила аккаунт: request.json против плана повтора — _retry_changes_account верен.
    request = read(job, "request.json")
    request["quota"] = "other-account-test"
    (job / "request.json").write_text(json.dumps(request), encoding="utf-8")
    changes = []
    real_changes = hw_run._retry_changes_account

    def changes_account(job, plan):  # noqa: E306  # путь классифицирован как смена аккаунта
        changes.append(real_changes(job, plan))
        return changes[-1]

    monkeypatch.setattr(hw_run, "_retry_changes_account", changes_account)
    preparing = threading.Event()  # повтор вошёл в подготовку
    release = threading.Event()

    def slow_prefix(tools, exe, cwd, job, extra=None, timings=None):  # noqa: E306
        preparing.set()
        release.wait(timeout=30)  # подготовка не кончается, пока тест не отпустит её
        return []

    monkeypatch.setattr(hw_run, "bwrap_prefix", slow_prefix)
    outcomes = {}

    def retry() -> None:
        # Путь лестницы повторов (run_task._run_task): перенос первой попытки, затем
        # _run_task_once с job=job.
        attempts = [{"n": 1, "reason": "rate_limited", "elapsed_s": 1.0, "answer_head": "",
                     "agent": "glm-pi", "model_key": "glm", "effort": None}]
        running = {"state": "running", "reason": None, "runner_pid": os.getpid(),
                   "runner_start": hw_run.start_ticks(os.getpid()), "attempts": attempts,
                   "started_at": time.time()}
        with hw_run.job_lock(job):
            hw_run._move_attempt(job, 1, "hi")
            hw_run.write_json(job / "status.json", running)
        outcomes["retry"] = hw_run._run_task_once("glm-pi", "hi", job=job, prior_attempts=attempts,
                                                  task_mode="review", workdir=retry_dir,
                                                  timeout_s=30, start_timeout_s=10)

    def neighbor() -> None:
        assert preparing.wait(timeout=30)  # сосед стартует, пока повтор ещё готовится
        try:
            outcomes["impl"] = hw_run.run_task("glm-pi", "hi", task_mode="implementation",
                                               workdir=neighbor_dir, timeout_s=30, start_timeout_s=10)
        except hw_run.HwRunError as exc:
            outcomes["impl"] = {"refused": str(exc)}
        finally:
            release.set()  # даже при отказе соседа повтор не ждёт таймаута подготовки

    threads = [threading.Thread(target=retry), threading.Thread(target=neighbor, name="neighbor")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    assert changes == [True]  # это действительно повтор со сменой аккаунта (slot_wait без new_job)
    assert outcomes["retry"]["status"] == "ok", outcomes["retry"]
    assert outcomes["impl"].get("status") == "ok", outcomes["impl"]  # не «замок занят»


def test_same_folder_start_refused_while_review_prepares(plain_env, tmp_path, monkeypatch):
    """Второй старт в ту же папку во время подготовки обзора (замок уже отпущен) отказывает
    «папка занята идущим заданием»: отказ даёт проверка занятости по видимому «starting»
    с живым раннером, а не общий замок; агент соседа не запускается и каталога задания
    не получает."""
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    preparing = threading.Event()
    release = threading.Event()

    def slow_prefix(tools, exe, cwd, job, extra=None, timings=None):  # noqa: E306
        preparing.set()
        release.wait(timeout=30)
        return []

    monkeypatch.setattr(hw_run, "bwrap_prefix", slow_prefix)
    fake(plain_env, "pi", _pi_says("ok"))
    work = tmp_path / "rev"
    work.mkdir()
    outcome = {}

    def review() -> None:
        outcome["result"] = hw_run.run_task("glm-pi", "hi", task_mode="review",
                                            workdir=work, timeout_s=30, start_timeout_s=10)

    thread = threading.Thread(target=review)
    thread.start()
    assert preparing.wait(timeout=30)
    try:
        hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=work,
                        timeout_s=30, start_timeout_s=10)
        raise AssertionError("старт в занятой папке прошёл")
    except hw_run.HwRunError as exc:
        refusal = str(exc)
    finally:
        release.set()
    thread.join(timeout=60)
    assert not thread.is_alive()
    assert "папка занята идущим заданием" in refusal, refusal
    assert outcome["result"]["status"] == "ok"  # обзор дорос до запуска и итога
    job_dirs = list((tmp_path / "jobs").glob("job-*"))
    assert len(job_dirs) == 1  # соседу каталог не создан: агент не запускался


def test_launch_failure_after_mkdir_never_leaves_a_job_without_status(plain_env, tmp_path, monkeypatch):
    """Сбой после создания каталога задания (отказ сборки обзора) не оставляет каталог
    без status.json: пишется пара статус+квитанция с причиной, отказ (rc 2) сохраняется."""
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))

    def refused_prefix(tools, exe, cwd, job, extra=None, timings=None):
        raise hw_run.HwRunError("review refused (confinement: refused): сборка префикса не удалась")

    monkeypatch.setattr(hw_run, "bwrap_prefix", refused_prefix)
    fake(plain_env, "pi", _pi_says("ok"))
    work = tmp_path / "repo"
    work.mkdir()
    with pytest.raises(hw_run.HwRunError):
        hw_run.run_task("glm-pi", "hi", task_mode="review", workdir=work, timeout_s=10, start_timeout_s=5)
    job_dirs = list((tmp_path / "jobs").glob("job-*"))
    assert job_dirs, "каталог задания создан"
    assert all((job / "status.json").exists() for job in job_dirs), "без status.json не остаётся"
    assert read(job_dirs[0], "status.json")["state"] == "failed"


def _wait_starting_job(jobs: Path, timeout_s: float = 30.0) -> Path:
    """Wait using the plugin's actual PID and start-time matcher."""
    import importlib.util

    path = hw_run.REPO_ROOT / "tools" / "hw-run" / "wrap" / "hw_run_view.py"  # мотор: тест подменяет jobs_root
    spec = importlib.util.spec_from_file_location("hw_run_view_start_lock_check", path)
    view = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(view)
    view.jobs_root = lambda: jobs
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        matches = view._bind_candidates(set(), os.getpid())
        if matches:
            assert len(matches) == 1
            return matches[0]
        time.sleep(0.05)
    raise AssertionError("задание в «starting» не появилось")


def _wait_published(job: Path, timeout_s: float = 10.0) -> None:
    """Дождаться публикации status.json и request.json с ограничением по времени."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if (job / "status.json").exists() and (job / "request.json").exists():
            return
        time.sleep(0.05)
    raise AssertionError(f"status.json и request.json не опубликованы за {timeout_s} с: {job}")


def test_tasks_lock_reports_holder_and_tolerates_invalid_metadata(plain_env):
    with hw_run.tasks_lock():
        lock = hw_run.state_dir() / 'tasks.lock'
        with pytest.raises(hw_run.HwRunError) as exc:
            with hw_run.tasks_lock(wait_s=0):
                pass
        assert str(os.getpid()) in str(exc.value)
        assert 'test_tasks_lock_reports_holder' in str(exc.value)
        for content in (b'', b'\xff\x00'):
            lock.write_bytes(content)
            with pytest.raises(hw_run.HwRunError, match='замок задач занят'):
                with hw_run.tasks_lock(wait_s=0):
                    pass


def test_tasks_lock_names_the_operation_behind_enter_context(plain_env):
    def start_job(stack):
        stack.enter_context(hw_run.tasks_lock())

    with contextlib.ExitStack() as stack:
        start_job(stack)
        with pytest.raises(hw_run.HwRunError, match=rf'pid={os.getpid()} operation=start_job'):
            with hw_run.tasks_lock(wait_s=0):
                pass


def test_tasks_lock_expiry_message_names_the_wait(monkeypatch):
    """Истечение очереди на замок — понятное сообщение со временем ожидания, а сам
    замок — очередь на десятки секунд (45 с), а не
    отказ через 10 секунд."""
    assert hw_run.TASKS_LOCK_WAIT_S > 10
    monkeypatch.setattr(hw_run, "TASKS_LOCK_WAIT_S", 0.2)
    with hw_run.tasks_lock():
        with pytest.raises(hw_run.HwRunError) as exc:
            with hw_run.tasks_lock():
                pass
    message = str(exc.value)
    assert "замок задач занят другим запуском" in message
    assert "ждали" in message and "повторите" in message


def test_job_binds_to_the_plugin_before_preparation_ends(plain_env, tmp_path, monkeypatch):
    """Задание видно плагину сразу после создания каталога — до конца подготовки (bwrap):
    status.json со state «starting» и runner_pid пишется под замком до bwrap_prefix, так
    что плагин может привязаться ещё во время подготовки.
    Привязка — по правилу _bind_candidates: runner_pid и совпадающий runner_start
    (возврат Codex по prev-rev, P2)."""
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    release = threading.Event()
    prepared = threading.Event()

    def slow_prefix(tools, exe, cwd, job, extra=None, timings=None):  # noqa: E306
        release.wait(timeout=30)  # подготовка не кончается, пока тест не отпустит её
        prepared.set()
        return []

    monkeypatch.setattr(hw_run, "bwrap_prefix", slow_prefix)
    fake(plain_env, "pi", _pi_says("ok"))
    work = tmp_path / "rev"
    work.mkdir()
    outcome = {}

    def review() -> None:
        outcome["result"] = hw_run.run_task("glm-pi", "hi", task_mode="review",
                                            workdir=work, timeout_s=30, start_timeout_s=10)

    thread = threading.Thread(target=review)
    thread.start()
    try:
        bound = _wait_starting_job(tmp_path / "jobs")
        _wait_published(bound)
        assert not prepared.is_set()  # найдено ДО окончания подготовки
        assert (bound / "request.json").exists()  # квитанция тоже уже записана: пишется до bwrap
        assert read(bound, "status.json")["workdir"] == str(work)
    finally:
        release.set()
    thread.join(timeout=60)
    assert not thread.is_alive()
    assert outcome["result"]["status"] == "ok"
    assert read(bound, "status.json")["state"] == "done"  # тот же каталог дорос до running и итога


def test_request_receipt_is_readable_during_preparation(plain_env, tmp_path, monkeypatch):
    """Квитанция request.json пишется до долгой подготовки песочницы (дефект 30.11):
    пока bwrap_prefix готовит обзор, у нового задания уже есть читаемая квитанция
    с workdir и task_mode — соседний старт сравнивает папки по ней, а не отказывает."""
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    release = threading.Event()

    def slow_prefix(tools, exe, cwd, job, extra=None, timings=None):  # noqa: E306
        release.wait(timeout=30)  # подготовка не кончается, пока тест не отпустит её
        return []

    monkeypatch.setattr(hw_run, "bwrap_prefix", slow_prefix)
    fake(plain_env, "pi", _pi_says("ok"))
    work = tmp_path / "rev"
    work.mkdir()
    outcome = {}

    def review() -> None:
        outcome["result"] = hw_run.run_task("glm-pi", "hi", task_mode="review",
                                            workdir=work, timeout_s=30, start_timeout_s=10)

    thread = threading.Thread(target=review)
    thread.start()
    try:
        bound = _wait_starting_job(tmp_path / "jobs")
        _wait_published(bound)
        request = read(bound, "request.json")  # квитанция читаема во время подготовки
        assert request["workdir"] == str(work)
        assert request["task_mode"] == "review"
    finally:
        release.set()
    thread.join(timeout=60)
    assert not thread.is_alive()
    assert outcome["result"]["status"] == "ok"


def test_dead_starting_job_without_request_only_blocks_its_own_folder(plain_env, tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    job = jobs / "job-20260101T000000-deadbe"
    job.mkdir(parents=True, mode=0o700)
    own, other = tmp_path / "own", tmp_path / "other"
    own.mkdir()
    other.mkdir()
    killed = []
    monkeypatch.setattr(hw_run, "kill_group", lambda pid, expect_start: killed.append((pid, expect_start)) or False)
    (job / "status.json").write_text(json.dumps({
        "state": "starting", "runner_pid": 999999999, "workdir": str(own),
        "pid": 12345, "pid_start": 42,
    }))
    check = lambda folder: hw_run._busy_task_or_folder(task_id=None, owner=None,
                                                       task_mode="implementation", workdir=folder)
    assert check(other) is None
    assert check(own)["job_id"] == job.name
    assert read(job, "status.json")["state"] == "lost"
    assert killed == [(12345, 42)]
    status = read(job, "status.json")
    status.pop("workdir")
    (job / "status.json").write_text(json.dumps(status))
    assert check(other) is None


def test_starting_with_dead_runner_is_lost_not_eternal(plain_env, tmp_path):
    """«starting» с мёртвым runner_pid — lost (runner_gone) с восстановленной квитанцией,
    а не вечная подготовка; у такого задания может не быть ни pid агента, ни request.json —
    читатели не падают (возврат Codex по prev-rev, P2)."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    job = jobs / "job-20260101T000000-deadbe"
    job.mkdir(mode=0o700)
    dead = subprocess.Popen(["true"])
    dead.wait()  # раннер подготовки умер, не опубликовав running
    (job / "status.json").write_text(json.dumps({
        "state": "starting", "reason": None,
        "runner_pid": dead.pid, "runner_start": hw_run.start_ticks(dead.pid),
        "task_id": "eco-1111", "owner": "test:unit", "started_at": time.time(),
    }), encoding="utf-8")
    status = hw_run.job_status(job)
    assert status["state"] == "lost"
    assert status["reason"] == "runner_gone"
    result = read(job, "result.json")  # восстановленная квитанция — без request.json и pid
    assert result["status"] == "failed" and result["reason"] == "runner_gone"
    assert result["recovered"] is True
    assert result["task_id"] == "eco-1111" and result["owner"] == "test:unit"


def test_busy_check_refuses_while_job_is_starting(plain_env, tmp_path):
    """Второй старт видит задание в живой подготовке занятым: job_status проецирует
    «starting» живого раннера в running, а квитанции ещё нет — отказ fail closed
    («не читается запрос»); с квитанцией в той же папке — обычное «папка занята»."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    job = jobs / "job-20260101T000001-cafe01"
    job.mkdir(mode=0o700)
    (job / "status.json").write_text(json.dumps({
        "state": "starting", "reason": None,
        "runner_pid": os.getpid(), "runner_start": hw_run.start_ticks(os.getpid()),
        "task_id": None, "owner": None, "started_at": time.time(),
    }), encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    busy = hw_run._busy_task_or_folder(task_id=None, owner=None, task_mode="implementation",
                                       workdir=other)
    assert busy is not None and busy["error"] == "не читается запрос идущего задания"
    assert busy["job_id"] == job.name  # отказ указывает держателя — задание в подготовке
    (job / "request.json").write_text(json.dumps({  # подготовка дошла до квитанции
        "agent": "glm-pi", "task_id": None, "owner": None,
        "workdir": str(other), "task_mode": "implementation",
    }), encoding="utf-8")
    busy = hw_run._busy_task_or_folder(task_id=None, owner=None, task_mode="review",
                                       workdir=other)
    assert busy is not None and busy["error"] == "папка занята идущим заданием"


def test_starting_job_with_workdir_blocks_only_its_own_conflicts(plain_env, tmp_path):
    """Задание в «starting» с живым раннером и status.json с workdir/task_mode (request.json
    ещё нет) держит свою папку для implementation и свою задачу за владельцем, а стартам в
    чужих каталогах не мешает (сбой 29.11, #680 п.5: тогда отказ «не читается запрос»
    получал и соседний каталог)."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    job = jobs / "job-20260101T000002-beef02"
    job.mkdir(mode=0o700)
    own, other = tmp_path / "own", tmp_path / "other"
    own.mkdir()
    other.mkdir()
    (job / "status.json").write_text(json.dumps({
        "state": "starting", "reason": None,
        "runner_pid": os.getpid(), "runner_start": hw_run.start_ticks(os.getpid()),
        "task_id": None, "owner": None, "started_at": time.time(),
        "workdir": str(own), "task_mode": "review",
    }), encoding="utf-8")
    check = lambda folder, mode: hw_run._busy_task_or_folder(task_id=None, owner=None,
                                                             task_mode=mode, workdir=folder)
    assert check(other, "review") is None  # чужая папка: никакой отказ
    assert check(other, "implementation") is None
    busy = check(own, "implementation")  # своя папка: держится идущим заданием
    assert busy is not None and busy["error"] == "папка занята идущим заданием"
    assert busy["job_id"] == job.name
    assert check(own, "review") is None  # два review рядом можно
    status = read(job, "status.json")
    status["task_id"], status["owner"] = "task-680", "codex:review"
    (job / "status.json").write_text(json.dumps(status), encoding="utf-8")
    busy = hw_run._busy_task_or_folder(task_id="task-680", owner="claude:main",
                                       task_mode="review", workdir=other)
    assert busy is not None and busy["error"] == "задача уже у другого владельца"
    assert busy["job_id"] == job.name


def test_cancel_during_starting_wins_before_the_agent_starts(plain_env, tmp_path, monkeypatch):
    """Отмена в окне «starting» (подготовка до запуска агента) побеждает: агент не
    стартует, задание получает конечную пару «отменено» — как отмена между попытками
    повтора; публикация running не затирает чужую отмену."""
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
        outcome["result"] = hw_run.run_task("glm-pi", "hi", task_mode="review",
                                            workdir=work, timeout_s=30, start_timeout_s=10)

    thread = threading.Thread(target=review)
    thread.start()
    job = _wait_starting_job(tmp_path / "jobs")
    cancelled = hw_run.cancel_job(job)
    assert cancelled["state"] == "cancelled"
    release.set()
    thread.join(timeout=60)
    assert not thread.is_alive()
    result = outcome["result"]
    assert result["status"] == "failed" and result["reason"] == "cancelled"
    assert result["answer"] == "" and result["rc"] is None  # агент не запускался
    assert read(job, "status.json")["state"] == "cancelled"


def test_cancel_wins_when_preparation_fails(plain_env, tmp_path, monkeypatch):
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    release = threading.Event()
    def fail_prefix(*args, **kwargs):
        release.wait(timeout=10)
        raise OSError("preparation failed")
    monkeypatch.setattr(hw_run, "bwrap_prefix", fail_prefix)
    fake(plain_env, "pi", _pi_says("ok"))
    work = tmp_path / "rev"
    work.mkdir()
    outcome = {}
    def run():
        outcome["result"] = hw_run.run_task("glm-pi", "hi", task_mode="review", workdir=work,
                                            timeout_s=15, start_timeout_s=5)
    thread = threading.Thread(target=run)
    thread.start()
    job = _wait_starting_job(tmp_path / "jobs")
    assert hw_run.cancel_job(job)["state"] == "cancelled"
    release.set()
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert read(job, "status.json")["state"] == "cancelled"
    assert outcome["result"]["reason"] == "cancelled"


def test_dead_starting_runner_without_pid_blocks_same_folder(plain_env, tmp_path):
    jobs = tmp_path / "jobs"
    job = jobs / "job-20260101T000000-deadbe"
    job.mkdir(parents=True, mode=0o700)
    dead = subprocess.Popen(["true"])
    dead.wait()
    (job / "status.json").write_text(json.dumps({"state": "starting", "runner_pid": dead.pid,
                                                  "runner_start": None, "started_at": time.time()}))
    (job / "request.json").write_text(json.dumps({"workdir": str(tmp_path), "task_mode": "implementation"}))
    busy = hw_run._busy_task_or_folder(task_id=None, owner=None, task_mode="implementation", workdir=tmp_path)
    assert busy is not None and busy["job_id"] == job.name


def test_killed_runner_before_pid_publication_blocks_live_agent_folder(plain_env, tmp_path):
    fake(plain_env, "pi", "exec sleep 60")
    work = tmp_path / "repo"
    work.mkdir()
    marker = tmp_path / "spawned-pid"
    runner = os.fork()
    if runner == 0:
        original = hw_run.write_json
        def pause_before_publish(path, data):
            if Path(path).name == "status.json" and data.get("state") == "running":
                marker.write_text(str(data["pid"]))
                time.sleep(30)
            return original(path, data)
        hw_run.write_json = pause_before_publish
        try:
            hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=work,
                            timeout_s=60, start_timeout_s=30)
        finally:
            os._exit(0)
    agent = None
    try:
        deadline = time.monotonic() + 20
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "agent was not spawned"
        agent = int(marker.read_text())
        assert os.getpgid(agent) == agent
        os.kill(runner, signal.SIGKILL)
        os.waitpid(runner, 0)
        runner = None
        busy = hw_run._busy_task_or_folder(task_id=None, owner=None,
                                           task_mode="implementation", workdir=work)
        assert busy is not None and busy["error"] == "папка занята идущим заданием"
        assert hw_run.pid_alive(agent)
    finally:
        if runner is not None:
            os.kill(runner, signal.SIGKILL)
            os.waitpid(runner, 0)
        if agent is not None:
            try:
                if os.getpgid(agent) == agent:
                    os.killpg(agent, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_symlink_into_a_repo_subfolder_is_not_broad(plain_env, tmp_path):
    """Симлинк на подпапку репозитория — законная рабочая папка: подъём по resolve()
    находит .git репозитория, который лексический проход через симлинк не видел, и лимит
    вложенных репозиториев не срабатывает (возврат Codex по prev-rev, P2)."""
    fake(plain_env, "pi", _pi_says("ok"))
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()  # git-корень репозитория
    _nested_repos(root / "task", hw_run.WORKDIR_MAX_NESTED_REPOS + 1, gitfile=True)  # «субмодули»
    alias = tmp_path / "alias"
    alias.symlink_to(root / "task", target_is_directory=True)
    result = hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=alias,
                             timeout_s=15, start_timeout_s=5)
    assert result["status"] == "ok"


def test_dotdot_relative_path_does_not_lift_the_limit(plain_env, tmp_path, monkeypatch):
    """Относительный путь с «..» в папку вне репозитория не снимает лимит: после
    absolute() «..» остаётся в пути, и лексический подъем видел .git «сквозь точки»;
    resolve() убирает «..» — отказ по счёту вложенных репозиториев честный
    (возврат Codex по prev-rev, P2)."""
    base = tmp_path / "base"
    base.mkdir()
    decoy = base / "repo"
    decoy.mkdir()
    (decoy / ".git").mkdir()  # приманка: видна лексическому проходу через «..»
    _nested_repos(base / "outside", hw_run.WORKDIR_MAX_NESTED_REPOS + 1)  # вне репозитория
    monkeypatch.chdir(base)
    with pytest.raises(hw_run.HwRunError) as exc:
        hw_run.refuse_broad_workdir(Path("repo/../outside").absolute())
    assert "вложенных git-репозиториев" in str(exc.value)
