"""Чистка старых записей заданий (hw_prune): сроки, защиты, читатели, замок.

Каталог заданий в тестах — только временный HW_RUN_JOBS; живой каталог тесты
не открывают. Возраст записи — время самого свежего файла внутри неё.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import importlib.util
import json
import os
import shutil
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_prune  # noqa: E402
import hw_run  # noqa: E402

_SEQ = 0


def new_job_name() -> str:
    """Имя в формате job-YYYYMMDDTHHMMSS-hex6: тот же формат, что пишут читатели."""
    global _SEQ
    _SEQ += 1
    return f"job-20261101T1200{_SEQ % 60:02d}-{_SEQ:06x}"


@pytest.fixture(autouse=True)
def prune_env(tmp_path, monkeypatch):
    """Каталог заданий и конфиг чистки — только во временном каталоге."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(mode=0o700)
    monkeypatch.setenv("HW_RUN_JOBS", str(jobs))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    return jobs


def make_job(root: Path, *, state="done", runner_pid=None, result=True,
             request_workdir=None, result_workdir=None, output=True, scratch=True) -> Path:
    job = root / new_job_name()
    job.mkdir()
    if scratch:
        (job / "scratch").mkdir()
        (job / "scratch" / "work.txt").write_text("s" * 256, encoding="utf-8")
    if output:
        (job / "stdout.txt").write_text(
            json.dumps({"type": "turn_end", "message": {"usage": {"output": 42, "reasoning": 0}}}) + "\n",
            encoding="utf-8")
        (job / "stderr.txt").write_text("plain stderr line\n", encoding="utf-8")
    status = {"state": state, "job_id": job.name, "started_at": time.time(), "owner": "test:prune"}
    if runner_pid is not None:
        status["runner_pid"] = runner_pid
    (job / "status.json").write_text(json.dumps(status), encoding="utf-8")
    if result:
        payload = {"status": "ok", "job_id": job.name, "job_dir": str(job), "rc": 0}
        if result_workdir:
            payload["workdir"] = result_workdir
        (job / "result.json").write_text(json.dumps(payload), encoding="utf-8")
    request_payload = {}
    if request_workdir is None and result_workdir is None:
        request_workdir = str(root)
    if request_workdir is not None:
        request_payload["workdir"] = request_workdir
    (job / "request.json").write_text(json.dumps(request_payload), encoding="utf-8")
    (job / "command.json").write_text(json.dumps({"argv": ["true"]}), encoding="utf-8")
    return job


def age_job(job: Path, days: float) -> None:
    old = time.time() - days * 86400
    for root, dirs, files in os.walk(job):
        for name in files + dirs:
            os.utime(os.path.join(root, name), (old, old), follow_symlinks=False)
    os.utime(job, (old, old), follow_symlinks=False)


def write_config(values: dict) -> None:
    d = Path(os.environ["XDG_CONFIG_HOME"]) / "hw-run"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    (d / "jobs.json").write_text(json.dumps(values), encoding="utf-8")


def test_leftover_review_layers_are_removed_from_finished_job(prune_env, tmp_path, request):
    """overlayfs оставляет каталог без прав: запись с ним всё равно чистится."""
    job = make_job(prune_env)
    layer = job / "overlay" / "0"
    (layer / "work" / "work").mkdir(parents=True)
    (layer / "upper").mkdir()
    (layer / "upper" / "data").write_text("x" * 100)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("safe")

    def restore():  # иначе уборка TMPDIR в CI падает
        for path in (victim, layer / "work" / "work"):
            with contextlib.suppress(FileNotFoundError):
                path.chmod(0o700)

    request.addfinalizer(restore)
    victim.chmod(0o500)
    (layer / "upper" / "external").symlink_to(victim, target_is_directory=True)
    age_job(job, 8)
    (layer / "work" / "work").chmod(0)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["compacted"] == 1 and stats["freed_bytes"] >= 100
    assert not (job / "overlay").exists() and not (job / "stdout.txt").exists()
    assert os.listdir(victim) == ["keep"]
    assert (victim / "keep").read_text() == "safe" and victim.stat().st_mode & 0o777 == 0o500
    assert all((job / n).exists() for n in ("result.json", "status.json", "request.json", "stderr.txt"))


@pytest.mark.parametrize("case", ["running", "fresh", "dry_run", "symlink"])
def test_review_layers_kept(prune_env, tmp_path, case):
    job = make_job(prune_env, **({"state": "running", "runner_pid": os.getpid()} if case == "running" else {}))
    real = tmp_path / "layers" if case == "symlink" else job / "overlay"
    real.mkdir()
    (real / "keep").write_text("safe")
    if case == "symlink":
        (job / "overlay").symlink_to(real, target_is_directory=True)
    age_job(job, 1 if case == "fresh" else 8)
    hw_prune.prune_jobs(time.time(), dry_run=case == "dry_run")
    assert (real / "keep").read_text() == "safe"


def test_removed_workdir_does_not_protect_the_record(prune_env, tmp_path):
    """Рабочая папка удалена: запись чистится; под живым worktree — остаётся."""
    job = make_job(prune_env, request_workdir=str(tmp_path / "gone" / "sub"))
    age_job(job, 8)
    gitdir = tmp_path / "gitdir"
    gitdir.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    inside = make_job(prune_env, request_workdir=str(wt / "gone"))
    age_job(inside, 8)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["compacted"] == 1
    assert not (job / "stdout.txt").exists() and (inside / "stdout.txt").exists()


# --- две ступени ----------------------------------------------------------------------------------


def test_old_finished_deleted_fresh_kept(prune_env):
    old = make_job(prune_env)
    age_job(old, 31)
    fresh = make_job(prune_env)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 1 and stats["compacted"] == 0
    assert not old.exists()
    assert fresh.exists() and (fresh / "stdout.txt").exists() and (fresh / "scratch").exists()


def test_compact_after_week_keeps_receipts(prune_env):
    job = make_job(prune_env)
    age_job(job, 8)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["compacted"] == 1 and stats["deleted"] == 0
    assert stats["freed_bytes"] > 0
    assert not (job / "stdout.txt").exists()
    assert (job / "stderr.txt").exists()  # маленький, нужен классификатору — не удаляется
    assert not (job / "scratch").exists()
    for name in ("result.json", "status.json", "request.json", "command.json"):
        assert (job / name).exists()
    # Повторный проход по свёрнутой записи ничего не делает (идемпотентность).
    again = hw_prune.prune_jobs(time.time())
    assert again["compacted"] == 0 and again["deleted"] == 0


def test_young_record_between_compact_and_retention_compacted_not_deleted(prune_env):
    job = make_job(prune_env)
    age_job(job, 8)  # 8 суток: свёртка есть, удаления нет
    hw_prune.prune_jobs(time.time())
    assert job.exists() and not (job / "stdout.txt").exists()


def test_empty_record_without_workdir_kept_after_retention(prune_env):
    stale = prune_env / new_job_name()
    stale.mkdir()
    (stale / ".lock").write_text("", encoding="utf-8")
    (stale / "empty").write_text("", encoding="utf-8")
    age_job(stale, 31)
    young = prune_env / new_job_name()
    young.mkdir()
    (young / "empty").write_text("", encoding="utf-8")
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 0
    assert stale.exists() and young.exists()


# --- незавершённые --------------------------------------------------------------------------------


def test_unfinished_runner_alive_stays(prune_env):
    job = make_job(prune_env, state="running", runner_pid=os.getpid())
    age_job(job, 60)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 0 and job.exists() and (job / "stdout.txt").exists()


def test_unfinished_locked_stays_and_probe_does_not_wait(prune_env):
    job = make_job(prune_env)
    age_job(job, 60)
    fd = os.open(job / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        started = time.monotonic()
        stats = hw_prune.prune_jobs(time.time())
        assert time.monotonic() - started < 2  # проба неблокирующая
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert stats["deleted"] == 0 and job.exists()


def test_no_result_means_not_finished(prune_env):
    job = make_job(prune_env, result=False)
    age_job(job, 60)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 0 and job.exists()


# --- защиты ---------------------------------------------------------------------------------------


def test_diffs_and_latest_job_protected(prune_env):
    sha = "a" * 40
    (prune_env / "_diffs" / sha).mkdir(parents=True)
    latest = make_job(prune_env)
    age_job(latest, 60)
    (prune_env / "_diffs" / sha / "attempts.json").write_text(
        json.dumps({"seq": 2, "latest": latest.name}), encoding="utf-8")
    other = make_job(prune_env)
    age_job(other, 31)
    stats = hw_prune.prune_jobs(time.time())
    assert latest.exists()
    assert (prune_env / "_diffs" / sha / "attempts.json").exists()
    assert not other.exists() and stats["deleted"] == 1


def test_linked_worktree_protected_plain_repo_not(prune_env, tmp_path):
    git_common = tmp_path / "git-common"  # цель gitdir обязана существовать
    git_common.mkdir()
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {git_common}\n", encoding="utf-8")  # файл: связанный worktree
    by_request = make_job(prune_env, request_workdir=str(worktree))
    age_job(by_request, 60)
    by_result = make_job(prune_env, result_workdir=str(worktree), request_workdir=None)
    age_job(by_result, 60)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)  # папка: обычный репозиторий, защиты нет
    plain = make_job(prune_env, request_workdir=str(repo))
    age_job(plain, 60)
    stats = hw_prune.prune_jobs(time.time())
    assert by_request.exists() and by_result.exists()
    assert not plain.exists() and stats["deleted"] == 1


def test_symlinks_not_followed(prune_env, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me", encoding="utf-8")
    linked_dir = tmp_path / "real-record"
    linked_dir.mkdir()
    (linked_dir / "stdout.txt").write_text("x", encoding="utf-8")
    link = prune_env / new_job_name()
    os.symlink(linked_dir, link)  # запись-симлинк наружу
    deletable = make_job(prune_env)
    os.symlink(outside, deletable / "scratch" / "out-link")  # ссылка внутри удаляемой записи
    age_job(deletable, 31)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 1 and not deletable.exists()
    assert link.is_symlink() and (linked_dir / "stdout.txt").exists()  # цель ссылки цела
    assert outside.exists()  # ссылка внутри записи не увела удаление наружу


def test_protected_names_skipped(prune_env):
    for name in ("_workspace", "_diffs", "random-folder"):
        path = prune_env / name
        path.mkdir()
        (path / "stdout.txt").write_text("x", encoding="utf-8")
        os.utime(path, (time.time() - 400 * 86400,) * 2)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["scanned"] == 0 and stats["deleted"] == 0
    assert all((prune_env / name / "stdout.txt").exists() for name in ("_workspace", "_diffs", "random-folder"))


# --- возраст --------------------------------------------------------------------------------------


def test_age_by_newest_file_not_folder_mtime(prune_env):
    a = make_job(prune_env)
    age_job(a, 31)
    b = make_job(prune_env)
    age_job(b, 31)
    os.utime(b, (time.time(), time.time()))  # папка свежая, файлы старые: возраст по файлам
    c = make_job(prune_env)
    old = time.time() - 31 * 86400
    os.utime(c, (old, old))  # папка старая, свежий файл внутри: не трогается
    (c / "stdout.txt").write_text("fresh content\n", encoding="utf-8")
    stats = hw_prune.prune_jobs(time.time())
    assert not a.exists() and not b.exists() and stats["deleted"] == 2
    assert c.exists() and (c / "stdout.txt").exists()


# --- общий замок задач ----------------------------------------------------------------------------


def test_busy_tasks_lock_skips_without_waiting(prune_env, tmp_path):
    job = make_job(prune_env)
    age_job(job, 31)
    state = hw_run.state_dir()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state / "tasks.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        started = time.monotonic()
        stats = hw_prune.prune_jobs(time.time())
        elapsed = time.monotonic() - started
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert stats["busy_tasks_lock"] is True
    assert elapsed < 2  # не ждала очередь замка задач
    assert job.exists()  # ничего не удалено


# --- сухой прогон и CLI ---------------------------------------------------------------------------


def test_dry_run_changes_nothing_and_counts(prune_env, capsys):
    old = make_job(prune_env)
    age_job(old, 31)
    mid = make_job(prune_env)
    age_job(mid, 8)
    stats = hw_prune.prune_jobs(time.time(), dry_run=True)
    assert stats["dry_run"] is True
    assert stats["deleted"] == 1 and stats["compacted"] == 1 and stats["freed_bytes"] > 0
    assert old.exists() and (mid / "stdout.txt").exists()
    code = hw_run.main(["prune", "--dry-run"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["dry_run"] is True and payload["deleted"] == 1 and payload["compacted"] == 1
    assert old.exists() and (mid / "stdout.txt").exists()


def test_prune_command_actually_prunes_and_logs(prune_env, capsys):
    old = make_job(prune_env)
    age_job(old, 31)
    code = hw_run.main(["prune"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 0
    assert payload["deleted"] == 1 and not old.exists()
    assert "hw-run prune" in captured.err and "удалено 1" in captured.err


def test_prune_stderr_log_from_automatic_pass(prune_env, capsys):
    old = make_job(prune_env)
    age_job(old, 31)
    hw_prune.prune_jobs(time.time())  # авто-проход без log_always
    assert "hw-run prune" in capsys.readouterr().err


# --- суточная отметка -----------------------------------------------------------------------------


def test_daily_gate_runs_once_per_day(prune_env):
    now = time.time()
    first = make_job(prune_env)
    age_job(first, 31)
    s1 = hw_prune.prune_jobs(now, daily_gate=True)
    assert not s1["daily_skipped"] and s1["deleted"] == 1 and not first.exists()
    assert hw_prune._marker_path().exists()
    second = make_job(prune_env)
    age_job(second, 31)
    s2 = hw_prune.prune_jobs(now, daily_gate=True)
    assert s2["daily_skipped"] is True and s2["deleted"] == 0 and second.exists()
    s3 = hw_prune.prune_jobs(now + 86400, daily_gate=True)
    assert not s3["daily_skipped"] and s3["deleted"] == 1 and not second.exists()


def test_task_start_hook_uses_daily_gate(prune_env):
    first = make_job(prune_env)
    age_job(first, 31)
    hw_run._daily_prune()  # сбой не поднимается, чистка идёт
    assert not first.exists()
    second = make_job(prune_env)
    age_job(second, 31)
    hw_run._daily_prune()  # второй старт в тот же день не чистит
    assert second.exists()


def test_budget_zero_exhausts_and_daily_gate_claims(prune_env):
    job = make_job(prune_env)
    age_job(job, 31)
    stats = hw_prune.prune_jobs(time.time(), budget_s=0.0)
    assert stats["budget_exhausted"] is True and stats["deleted"] == 0 and job.exists()
    hw_prune.prune_jobs(time.time(), budget_s=0.0, daily_gate=True)
    assert hw_prune._marker_path().exists()


# --- конфиг ---------------------------------------------------------------------------------------


def test_config_clamped_and_broken_config_defaults(prune_env):
    write_config({"compact_days": 0, "retention_days": 10**6})
    assert hw_prune.load_config() == {"compact_days": 1, "retention_days": 730}
    write_config({"compact_days": "many"})
    assert hw_prune.load_config() == dict(hw_prune.DEFAULTS)
    write_config({"compact_days": 2, "retention_days": 3})
    job = make_job(prune_env)
    age_job(job, 3.5)  # старше retention_days=3: удаление раньше свёртки
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 1 and stats["compact_days"] == 2


# --- читатели -------------------------------------------------------------------------------------


def test_readers_after_prune(prune_env):
    fresh = make_job(prune_env)
    compacted = make_job(prune_env)
    age_job(compacted, 8)
    deleted = make_job(prune_env)
    age_job(deleted, 31)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["compacted"] == 1 and stats["deleted"] == 1

    import hw_scores
    tokens, complete = hw_scores.stdout_output_tokens(fresh)
    assert tokens == 42 and complete is True
    assert hw_scores.stdout_output_tokens(compacted) == (None, False)  # свёрнутая — без исключения

    sys.path.insert(0, str(hw_run.REPO_ROOT / "tools"))
    import morning_report
    owners = morning_report.load_jobs(hw_run.jobs_root(), time.time())
    assert isinstance(owners, dict)
    names = {entry["label"] for jobs in owners.values() for entry in jobs["jobs"]}
    assert fresh.name in names and compacted.name in names and deleted.name not in names

    import hw_board
    assert hw_board.orphan_jobs() == []

    view = hw_run.hw_run_view()
    assert isinstance(view._job_status(fresh.name), dict)
    assert isinstance(view._request_safe_fields(compacted.name), dict)

    scripts = hw_run.REPO_ROOT / "tools" / "claude-plugins" / "hw-run" / "scripts"
    spec = importlib.util.spec_from_file_location("hw_run_classify_prune", scripts / "hw_run_classify.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "category" in module.classify(compacted.name)
    assert "category" in module.classify(fresh.name)

    entries = hw_run.list_jobs()
    ids = {entry["job_id"] for entry in entries}
    assert fresh.name in ids and compacted.name in ids and deleted.name not in ids


# --- TOCTOU и fd-дисциплина (возврат 1) -----------------------------------------------------------


def test_jobs_root_symlink_cancels_pass(prune_env, tmp_path):
    """Корень-симлинк наружу: проход отменяется целиком (O_DIRECTORY|O_NOFOLLOW),
    за ссылкой ничего не удаляется (P1, возврат 1)."""
    real = tmp_path / "real-jobs"
    real.mkdir(mode=0o700)
    job = real / new_job_name()
    job.mkdir()
    (job / "stdout.txt").write_text("keep\n", encoding="utf-8")
    (job / "status.json").write_text(json.dumps({"state": "done"}), encoding="utf-8")
    (job / "result.json").write_text(json.dumps({"status": "ok", "rc": 0}), encoding="utf-8")
    (job / "request.json").write_text("{}", encoding="utf-8")
    age_job(job, 31)
    prune_env.rmdir()  # каталог заданий из фикстуры заменяем симлинком наружу
    os.symlink(real, prune_env)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 0
    assert job.exists() and (job / "stdout.txt").exists()


def test_swapped_record_name_not_deleted(prune_env):
    """Подмена записи другой папкой между решением и удалением: имя сверяется
    с (dev, ino) из скана, чужой каталог не удаляется, снаружи цел."""
    job = make_job(prune_env)
    age_job(job, 31)
    orig_consider = hw_prune._consider

    def hook(*args, **kwargs):
        decision = orig_consider(*args, **kwargs)
        shutil.rmtree(job)  # подмена уже после проверки замка и решения
        decoy = job / "decoy"
        decoy.mkdir(parents=True)
        (decoy / "victim.txt").write_text("innocent\n", encoding="utf-8")
        return decision

    monkeypatch_context = pytest.MonkeyPatch()
    monkeypatch_context.setattr(hw_prune, "_consider", hook)
    try:
        stats = hw_prune.prune_jobs(time.time())
    finally:
        monkeypatch_context.undo()
    assert stats["deleted"] == 0
    assert (job / "decoy" / "victim.txt").exists()


def test_fifo_and_dir_lock_record_unknown_and_fast(prune_env):
    """FIFO или каталог на месте .lock: запись «неизвестно», проход не виснет
    (O_NONBLOCK на открытии замка), ничего не удаляется."""
    fifo_job = make_job(prune_env)
    os.mkfifo(fifo_job / ".lock")  # FIFO вместо обычного файла .lock
    dir_job = make_job(prune_env)
    (dir_job / ".lock").mkdir()  # каталог вместо .lock
    age_job(fifo_job, 31)
    age_job(dir_job, 31)
    started = time.monotonic()
    stats = hw_prune.prune_jobs(time.time())
    assert time.monotonic() - started < 5
    assert stats["deleted"] == 0
    assert fifo_job.exists() and dir_job.exists()


def test_tasks_lock_released_during_record_phase(prune_env):
    """Общий замок задач держится только на фазу списка кандидатов: во время
    разборки записи он уже отпущен (P2, возврат 1)."""
    job = make_job(prune_env)
    age_job(job, 31)
    state = hw_run.state_dir()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = state / "tasks.lock"
    observed = {"held": False}
    orig_consider = hw_prune._consider

    def hook(*args, **kwargs):
        fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                observed["held"] = True  # замок всё ещё держится — так не должно быть
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        return orig_consider(*args, **kwargs)

    monkeypatch_context = pytest.MonkeyPatch()
    monkeypatch_context.setattr(hw_prune, "_consider", hook)
    try:
        stats = hw_prune.prune_jobs(time.time())
    finally:
        monkeypatch_context.undo()
    assert observed["held"] is False
    assert stats["deleted"] == 1 and not job.exists()


def test_budget_checked_inside_record_walk(prune_env, monkeypatch):
    """Дедлайн бюджета проверяется и внутри обхода одной записи: сработал —
    запись не тронута и проход помечен как незавершённый."""
    job = make_job(prune_env)
    age_job(job, 31)
    calls = {"n": 0}

    def fake_budget_check(_deadline):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise hw_prune._BudgetExhausted

    monkeypatch.setattr(hw_prune, "_budget_check", fake_budget_check, raising=False)
    stats = hw_prune.prune_jobs(time.time(), budget_s=60.0)
    assert stats["budget_exhausted"] is True
    assert stats["deleted"] == 0
    assert job.exists() and (job / "stdout.txt").exists()


def test_request_only_with_live_worktree_kept(prune_env, tmp_path):
    """Запись 31 сутки, только request.json, workdir — живой связанный worktree:
    защита проверяется до любого решения, запись не удаляется (P2, возврат 1)."""
    git_common = tmp_path / "git-common"
    git_common.mkdir()
    wt = tmp_path / "wt-live"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {git_common}\n", encoding="utf-8")
    job = prune_env / new_job_name()
    job.mkdir()
    (job / "request.json").write_text(json.dumps({"workdir": str(wt)}), encoding="utf-8")
    age_job(job, 31)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 0 and job.exists()
    # Мёртвый workdir (gitdir не существует) защиты не даёт.
    wt2 = tmp_path / "wt-dead"
    wt2.mkdir()
    (wt2 / ".git").write_text("gitdir: /nonexistent/hw-agents\n", encoding="utf-8")
    job2 = prune_env / new_job_name()
    job2.mkdir()
    (job2 / "request.json").write_text(json.dumps({"workdir": str(wt2)}), encoding="utf-8")
    age_job(job2, 31)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 1 and not job2.exists() and job.exists()


def test_attempts_read_error_cancels_whole_pass(prune_env):
    """Любая ошибка чтения _diffs/*/attempts.json отменяет и удаление, и свёртку
    во всём проходе (fail closed)."""
    sha = "a" * 40
    (prune_env / "_diffs" / sha).mkdir(parents=True)
    (prune_env / "_diffs" / sha / "attempts.json").mkdir()  # каталог вместо индекса
    old = make_job(prune_env)
    mid = make_job(prune_env)
    age_job(old, 31)
    age_job(mid, 8)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 0 and stats["compacted"] == 0
    assert stats["pass_cancelled"] is True
    assert old.exists() and (mid / "stdout.txt").exists()


def test_untrusted_json_records_untouched(prune_env):
    """Недоверенный status.json (больше лимита, runner_pid не int или вне
    диапазона, битый JSON) — запись «неизвестно», не удаляется и не сворачивается."""
    big = make_job(prune_env)
    (big / "status.json").write_text(
        json.dumps({"state": "done", "pad": "x" * (hw_prune._JSON_LIMIT + 10)}), encoding="utf-8")
    str_pid = make_job(prune_env)
    (str_pid / "status.json").write_text(
        json.dumps({"state": "done", "runner_pid": "999999999"}), encoding="utf-8")
    huge_pid = make_job(prune_env)
    (huge_pid / "status.json").write_text(
        json.dumps({"state": "done", "runner_pid": 2 ** 40}), encoding="utf-8")
    corrupt = make_job(prune_env)
    (corrupt / "status.json").write_text("{oops", encoding="utf-8")
    for job in (big, str_pid, huge_pid, corrupt):
        age_job(job, 31)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["deleted"] == 0 and stats["compacted"] == 0
    for job in (big, str_pid, huge_pid, corrupt):
        assert job.exists() and (job / "stdout.txt").exists()


def test_git_file_must_point_to_existing_gitdir(prune_env, tmp_path):
    """Защита worktree: .git — обычный файл, первая строка «gitdir: <путь>» и
    путь существует; битая строка или несуществующий gitdir защиты не дают."""
    good = tmp_path / "good-main"
    good.mkdir()

    def record(git_text: str, name: str) -> Path:
        wd = tmp_path / name
        wd.mkdir()
        (wd / ".git").write_text(git_text, encoding="utf-8")
        job = make_job(prune_env, request_workdir=str(wd))
        age_job(job, 31)
        return job

    live = record(f"gitdir: {good}\n", "wt-live")
    junk = record("not a gitdir line\n", "wt-junk")
    dead = record("gitdir: /nonexistent/hw-agents\n", "wt-dead")
    plainrepo = tmp_path / "plain"
    (plainrepo / ".git").mkdir(parents=True)
    plain = make_job(prune_env, request_workdir=str(plainrepo))
    age_job(plain, 31)
    stats = hw_prune.prune_jobs(time.time())
    assert live.exists()
    assert not junk.exists() and not dead.exists() and not plain.exists()
    assert stats["deleted"] == 3


def test_config_nan_and_infinity_use_defaults(prune_env):
    """NaN и бесконечность в конфиге — значения по умолчанию, проход не падает."""
    write_config({"compact_days": float("nan"), "retention_days": 1e999})
    assert hw_prune.load_config() == dict(hw_prune.DEFAULTS)
    stats = hw_prune.prune_jobs(time.time())
    assert stats["compact_days"] == 7 and stats["retention_days"] == 30


def test_daily_gate_recheck_after_lock(prune_env, monkeypatch):
    """Отметка перепроверяется под tasks_lock: если другой процесс уже прошёл
    сегодня, проход не выполняется и отметка не ставится повторно."""
    job = make_job(prune_env)
    age_job(job, 31)
    answers = iter([True, False])  # первый раз — назначен, под замком — уже прошёл
    monkeypatch.setattr(hw_prune, "_daily_due", lambda now: next(answers))
    stats = hw_prune.prune_jobs(time.time(), daily_gate=True)
    assert stats["daily_skipped"] is True
    assert stats["deleted"] == 0 and job.exists()
    assert not hw_prune._marker_path().exists()


def test_daily_marker_fifo_does_not_hang(prune_env):
    """FIFO или слишком большой файл на месте отметки: чтение безопасное,
    проход назначен, ничего не виснет."""
    state = hw_run.state_dir()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.mkfifo(state / "prune_daily.mark")
    started = time.monotonic()
    due = hw_prune._daily_due(time.time())
    assert time.monotonic() - started < 2
    assert due is True
    (state / "prune_daily.mark").unlink()
    (state / "prune_daily.mark").write_text("x" * 4096, encoding="utf-8")  # больше лимита
    assert hw_prune._daily_due(time.time()) is True


def test_daily_marker_write_atomic(prune_env):
    """Запись отметки — mkstemp (O_EXCL, 0600) + os.replace, без мусора .tmp."""
    now = time.time()
    hw_prune._mark_daily(now)
    assert hw_prune._daily_due(now) is False
    assert not list(hw_run.state_dir().glob(f"{hw_prune._MARKER_NAME}.*.tmp"))
    st = os.stat(hw_prune._marker_path())
    assert stat.S_ISREG(st.st_mode) and st.st_mode & 0o777 == 0o600
    hw_prune._mark_daily(now + 86400)
    assert hw_prune._daily_due(now + 86400) is False
    assert hw_prune._daily_due(now) is True  # на следующий день проход снова назначен


# --- свёртка без stderr и читатели (возврат 1) ----------------------------------------------------


def test_compact_keeps_stderr_and_classify(prune_env):
    """Свёртка не удаляет stderr.txt: классификатор даёт ту же категорию и дату
    сброса до и после свёртки."""
    job = make_job(prune_env, output=False)
    (job / "stdout.txt").write_text("noise\n", encoding="utf-8")
    (job / "stderr.txt").write_text("provider rate limit (429), try again in 5 hours\n", encoding="utf-8")
    # результат не «ok»: иначе классификатор пропускает скан лимита
    (job / "result.json").write_text(
        json.dumps({"status": "failed", "job_id": job.name, "rc": 1, "reason": ""}), encoding="utf-8")
    age_job(job, 8)
    scripts = hw_run.REPO_ROOT / "tools" / "claude-plugins" / "hw-run" / "scripts"
    spec = importlib.util.spec_from_file_location("hw_run_classify_item7", scripts / "hw_run_classify.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    before = module.classify(job.name)
    assert before["category"] == "limit_5h"
    stats = hw_prune.prune_jobs(time.time())
    assert stats["compacted"] == 1
    assert not (job / "stdout.txt").exists()
    assert (job / "stderr.txt").exists()  # остался: маленький, нужен классификатору
    after = module.classify(job.name)
    assert after["category"] == before["category"]
    assert after["until"] == before["until"] and after["until"]


@pytest.mark.parametrize("exc", [
    FileNotFoundError(errno.ENOENT, "vanished"),
    NotADirectoryError(errno.ENOTDIR, "vanished"),
])
def test_list_skips_record_that_vanished(prune_env, monkeypatch, capsys, exc):
    """Запись исчезла между exists() и открытием .lock: list возвращает остальные
    записи и завершается с кодом 0 (P2, возврат 1)."""
    victim = make_job(prune_env)
    keeper = make_job(prune_env)
    real_lock = hw_run.job_lock

    def fake_lock(job):
        if job.name == victim.name:
            raise exc  # каталог исчез между exists() и открытием .lock
        return real_lock(job)

    monkeypatch.setattr(hw_run, "job_lock", fake_lock)
    entries = hw_run.list_jobs()
    ids = {entry["job_id"] for entry in entries}
    assert keeper.name in ids and victim.name not in ids
    code = hw_run.main(["list"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    listed = {entry["job_id"] for entry in payload["jobs"]}
    assert keeper.name in listed and victim.name not in listed


# --- ночной цикл ----------------------------------------------------------------------------------


def test_night_prune_helper_acts_and_swallows_errors(prune_env, monkeypatch):
    old = make_job(prune_env)
    age_job(old, 31)
    import hw_night
    stats = hw_night._prune_records()
    assert stats is not None and stats["deleted"] == 1 and not old.exists()

    def boom(*_args, **_kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(hw_prune, "prune_jobs", boom)
    assert hw_night._prune_records() is None  # сбой чистки не влияет на цикл


def test_review_replaced_name_during_size_count_is_not_deleted(prune_env, monkeypatch):
    job = make_job(prune_env, request_workdir=str(prune_env))
    age_job(job, 31)
    original = hw_prune._tree_size_fd
    swapped = False

    def swap(fd, deadline, **kwargs):
        nonlocal swapped
        size = original(fd, deadline)
        if not swapped:
            swapped = True
            job.rename(prune_env / 'saved')
            job.mkdir()
            (job / 'victim').write_text('keep')
        return size

    monkeypatch.setattr(hw_prune, '_tree_size_fd', swap)
    hw_prune.prune_jobs(time.time())
    assert (job / 'victim').read_text() == 'keep'


def test_review_invalid_attempts_stops_all(prune_env):
    job = make_job(prune_env, request_workdir=str(prune_env))
    age_job(job, 31)
    index = prune_env / '_diffs' / 'slot' / 'attempts.json'
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({'seq': 1, 'latest': [job.name]}))
    stats = hw_prune.prune_jobs(time.time())
    assert stats['pass_cancelled'] and job.exists()


def test_review_nonregular_status_kept(prune_env):
    job = make_job(prune_env, result=False, request_workdir=str(prune_env))
    (job / 'status.json').unlink()
    (job / 'status.json').symlink_to('missing')
    age_job(job, 31)
    hw_prune.prune_jobs(time.time())
    assert job.exists() and (job / 'stdout.txt').exists()


def test_review_unknown_workdir_kept(prune_env):
    job = make_job(prune_env)
    (job / 'request.json').write_text('{}')
    age_job(job, 31)
    hw_prune.prune_jobs(time.time())
    assert job.exists()


def test_review_nested_worktree_kept(prune_env, tmp_path):
    wt = tmp_path / 'wt'
    sub = wt / 'subdir'
    sub.mkdir(parents=True)
    (wt / '.git').write_text(f'gitdir: {tmp_path}\n')
    job = make_job(prune_env, request_workdir=str(sub))
    age_job(job, 31)
    hw_prune.prune_jobs(time.time())
    assert job.exists() and (job / 'stdout.txt').exists()


def test_review_missing_workdir_kept(prune_env, tmp_path):
    job = make_job(prune_env, request_workdir=str(tmp_path / 'missing' / 'subdir'))
    age_job(job, 31)
    hw_prune.prune_jobs(time.time())
    # запись и квитанции остаются, журнал вывода сворачивается
    assert (job / 'result.json').exists() and (job / 'request.json').exists()
    assert not (job / 'stdout.txt').exists()


def test_review_daily_claim_precedes_processing(prune_env, monkeypatch):
    job = make_job(prune_env, request_workdir=str(prune_env))
    age_job(job, 31)
    original = hw_prune._process
    seen = []

    def process(*args, **kwargs):
        if not seen:
            seen.append(None)
            seen[0] = hw_prune.prune_jobs(time.time(), daily_gate=True)['daily_skipped']
        return original(*args, **kwargs)

    monkeypatch.setattr(hw_prune, '_process', process)
    hw_prune.prune_jobs(time.time(), daily_gate=True)
    assert seen == [True]


def test_review_huge_config_defaults(prune_env):
    write_config({'compact_days': 10**400})
    assert hw_prune.load_config() == hw_prune.DEFAULTS


def test_review_diffs_read_outside_lock(prune_env, monkeypatch):
    original = hw_prune._diffs_protected
    observed = []

    def check(fd, *args):
        with hw_run.tasks_lock(wait_s=0.0):
            observed.append(True)
        return original(fd, *args)

    monkeypatch.setattr(hw_prune, '_diffs_protected', check)
    hw_prune.prune_jobs(time.time())
    assert observed == [True]


def test_review_help_keeps_stderr(capsys):
    with pytest.raises(SystemExit):
        hw_run.main(['prune', '--help'])
    text = capsys.readouterr().out
    assert 'stderr.txt остаётся' in ' '.join(text.split())


def test_review_config_fifo_nonblocking(prune_env):
    path = hw_prune.config_path()
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    before = time.monotonic()
    assert hw_prune.load_config() == hw_prune.DEFAULTS
    assert time.monotonic() - before < 2


def test_review_lock_listing_obeys_budget(prune_env, monkeypatch):
    for _ in range(10):
        make_job(prune_env, request_workdir=str(prune_env))
    ticks = iter([0.0, 0.4, 0.8, 1.2, 1.6])
    monkeypatch.setattr(hw_prune.time, 'monotonic', lambda: next(ticks, 1.6))
    result = hw_prune.prune_jobs(time.time(), budget_s=1.0)
    assert result['budget_exhausted'] and result['scanned'] == 0


def test_review_recover_interrupted_quarantine(prune_env):
    trash = prune_env / '_prune_trash'
    trash.mkdir(mode=0o700)
    name = new_job_name() + '.12345678'
    item = trash / name
    item.mkdir()
    (item / 'file').write_text('stale')
    st = item.stat()
    (trash / (name + '.expected')).write_text(f'{st.st_dev} {st.st_ino}')
    hw_prune.prune_jobs(time.time())
    assert not item.exists() and not (trash / (name + '.expected')).exists()


def test_review_recovery_refuses_wrong_inode(prune_env):
    trash = prune_env / '_prune_trash'
    trash.mkdir(mode=0o700)
    name = new_job_name() + '.12345678'
    item = trash / name
    item.mkdir()
    (item / 'file').write_text('keep')
    (trash / (name + '.expected')).write_text('0 0')
    hw_prune.prune_jobs(time.time())
    assert (item / 'file').read_text() == 'keep'


def test_review_morning_report_ignores_trash(prune_env):
    sys.path.insert(0, str(hw_run.REPO_ROOT / 'tools'))
    import morning_report
    trash = prune_env / '_prune_trash'
    trash.mkdir()
    (trash / 'status.json').write_text(json.dumps({'owner': 'test:prune', 'started_at': time.time()}))
    assert morning_report.load_jobs(prune_env, time.time()) == {}


def test_review_list_and_board_ignore_trash(prune_env):
    import hw_board
    trash = prune_env / '_prune_trash'
    trash.mkdir()
    (trash / 'status.json').write_text(json.dumps({'state': 'running', 'runner_pid': 99999999}))
    assert hw_run.list_jobs() == []
    assert hw_board.orphan_jobs() == []


def test_review_daily_marker_failure_cancels(prune_env, monkeypatch):
    job = make_job(prune_env, request_workdir=str(prune_env))
    age_job(job, 31)
    monkeypatch.setattr(hw_prune, '_mark_daily', lambda now: False)
    stats = hw_prune.prune_jobs(time.time(), daily_gate=True)
    assert stats['pass_cancelled'] and job.exists()


def test_review_mismatch_with_occupied_name_stays_in_quarantine(prune_env, monkeypatch):
    job = make_job(prune_env, request_workdir=str(prune_env))
    age_job(job, 31)
    original = os.rename
    swapped = False

    def rename(src, dst, **kwargs):
        nonlocal swapped
        if src == job.name and not swapped:
            swapped = True
            job.rename(prune_env / 'saved-original')
            job.mkdir()
            (job / 'victim').write_text('keep')
            original(src, dst, **kwargs)
            job.mkdir()
            (job / 'new').write_text('new')
            return
        return original(src, dst, **kwargs)

    monkeypatch.setattr(os, 'rename', rename)
    hw_prune.prune_jobs(time.time())
    assert (job / 'new').read_text() == 'new'
    held = list((prune_env / '_prune_trash').glob('hold-*'))
    assert len(held) == 1 and (held[0] / 'victim').read_text() == 'keep'
    hw_prune.prune_jobs(time.time())
    assert (held[0] / 'victim').read_text() == 'keep'


# --- раунд 3 ревью: «есть сомнение — не удалять» ------------------------------------------------


def test_review3_symlink_workdir_to_worktree_subdir_kept(prune_env, tmp_path):
    wt = tmp_path / 'wt3'
    sub = wt / 'subdir'
    sub.mkdir(parents=True)
    (wt / '.git').write_text(f'gitdir: {tmp_path}\n')
    alias = tmp_path / 'alias3'
    alias.symlink_to(sub)
    job = make_job(prune_env, request_workdir=str(alias))
    age_job(job, 31)
    hw_prune.prune_jobs(time.time())
    assert job.exists() and (job / 'stdout.txt').exists()


def test_review3_lost_with_unverified_survivors_kept(prune_env):
    job = make_job(prune_env)
    status = json.loads((job / 'status.json').read_text(encoding='utf-8'))
    status.update(state='lost', survivors_unverified=True)
    (job / 'status.json').write_text(json.dumps(status), encoding='utf-8')
    age_job(job, 31)
    hw_prune.prune_jobs(time.time())
    assert job.exists() and (job / 'stdout.txt').exists()


def test_review3_unopenable_subdir_makes_age_unknown(prune_env, monkeypatch):
    job = make_job(prune_env)
    age_job(job, 31)
    real_open = hw_prune.os.open

    def fake_open(path, flags, *args, **kwargs):
        if path == 'scratch' and 'dir_fd' in kwargs:
            raise OSError(errno.EMFILE, 'fake: too many open files')
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(hw_prune.os, 'open', fake_open)
    stats = hw_prune.prune_jobs(time.time())
    assert stats['deleted'] == 0 and stats['compacted'] == 0
    assert job.exists() and (job / 'stdout.txt').exists()


def test_review3_budget_exhausted_during_size_count_does_not_delete(prune_env, monkeypatch):
    job = make_job(prune_env)
    age_job(job, 31)

    def exhausted(fd, deadline, **kwargs):
        raise hw_prune._BudgetExhausted

    monkeypatch.setattr(hw_prune, '_tree_size_fd', exhausted)
    hw_prune.prune_jobs(time.time())
    assert job.exists() and (job / 'stdout.txt').exists()


def test_review3_diffs_and_trash_listing_obey_deadline(prune_env):
    slot = prune_env / '_diffs' / 'slot1'
    slot.mkdir(parents=True)
    (slot / 'attempts.json').write_text(json.dumps({'seq': 1, 'latest': new_job_name()}), encoding='utf-8')
    trash = prune_env / '_prune_trash'
    trash.mkdir(mode=0o700)
    (trash / 'not-a-marker').write_text('x', encoding='utf-8')
    fd = os.open(prune_env, os.O_RDONLY | os.O_DIRECTORY)
    try:
        past = time.monotonic() - 1
        assert hw_prune._diffs_protected(fd, past) == (set(), False)
        with pytest.raises(hw_prune._BudgetExhausted):
            hw_prune._clean_trash(fd, past)
    finally:
        os.close(fd)


def test_review3_broken_stderr_does_not_block_task_start(monkeypatch):
    class Broken:
        def write(self, text):
            raise BrokenPipeError('fake')

        def flush(self):
            raise BrokenPipeError('fake')

    def failing(*args, **kwargs):
        raise OSError('fake prune failure')

    monkeypatch.setattr(hw_prune, 'prune_jobs', failing)
    monkeypatch.setattr(sys, 'stderr', Broken())
    hw_run._daily_prune()  # не должно поднять исключение


# --- раунд 4 ревью --------------------------------------------------------------------------------


def test_review4_unreadable_during_size_count_does_not_delete(prune_env, monkeypatch):
    job = make_job(prune_env)
    age_job(job, 31)
    real_walk = hw_prune._walk_fd
    calls = []

    def walk(fd, deadline, see):
        calls.append(fd)
        if len(calls) >= 2:  # возраст определён, а подсчёт размера перед удалением сорвался
            raise hw_prune._Unreadable('fake: EMFILE on second walk')
        return real_walk(fd, deadline, see)

    monkeypatch.setattr(hw_prune, '_walk_fd', walk)
    stats = hw_prune.prune_jobs(time.time())
    assert len(calls) >= 2
    assert stats['deleted'] == 0
    assert job.exists() and (job / 'request.json').exists()


def test_review4_diffs_deadline_during_last_slot_cancels(prune_env, monkeypatch):
    slot = prune_env / '_diffs' / 'slot1'
    slot.mkdir(parents=True)
    (slot / 'attempts.json').write_text(json.dumps({'seq': 1, 'latest': new_job_name()}), encoding='utf-8')
    ticks = iter([0.0, 0.0])

    class Clock:
        @staticmethod
        def monotonic():
            return next(ticks, 100.0)  # время вышло во время чтения последнего слота

    monkeypatch.setattr(hw_prune, 'time', Clock)
    fd = os.open(prune_env, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert hw_prune._diffs_protected(fd, 10.0) == (set(), False)
    finally:
        os.close(fd)
