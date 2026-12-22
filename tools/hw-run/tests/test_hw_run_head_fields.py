"""Аудит П7: журнал задания — SHA и ветка до/после, HW_RUN_JOB_ID у ребёнка.

head_start/head_end/branch пишутся в status.json/result.json; сбой git даёт null
и не ломает задание. Ребёнок (гейты, CI) получает HW_RUN_JOB_ID, чтобы ждать слота
с привязкой к заданию (журнал waits.jsonl пишет orchestration/hw_permit.py).
"""

import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
from test_hw_run import _pi_says, fake, plain_env, read  # noqa: E402, F401  (plain_env — fixture)
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)


def _git(path: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(path), *args],
        check=True, capture_output=True, text=True,
    )
    return out.stdout.strip()


def _git_repo(path: Path) -> tuple[str, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.test")
    _git(path, "config", "user.name", "test")
    (path / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(path, "add", "seed.txt")
    _git(path, "commit", "-qm", "seed")
    return _git(path, "rev-parse", "HEAD"), _git(path, "rev-parse", "--abbrev-ref", "HEAD")


def test_head_fields_recorded_for_implementation(plain_env, tmp_path):
    """Правка в git-папке: result.json и финальный status.json знают SHA до, ветку и SHA после."""
    fake(plain_env, "pi", 'echo edited >> seed.txt\n' + _pi_says("готово"))
    repo = tmp_path / "wt"
    head, branch = _git_repo(repo)
    assert hw_run.main([
        "task", "--agent", "glm-pi", "--task-mode", "implementation",
        "--workdir", str(repo), "правь",
    ]) == 0
    job = next((tmp_path / "jobs").glob("job-*"))
    result = read(job, "result.json")
    status = read(job, "status.json")
    assert result["head_start"] == head
    assert result["branch"] == branch
    assert result["head_end"] == head  # фейк файлов не коммитил — HEAD тот же
    assert status["head_start"] == head
    assert status["branch"] == branch
    assert status["head_end"] == head


def test_head_end_moves_when_agent_commits(plain_env, tmp_path):
    """Агент закоммитил — head_end показывает HEAD после задания."""
    fake(plain_env, "pi", 'git commit -q --allow-empty -m agent\n' + _pi_says("закоммитил"))
    repo = tmp_path / "wt"
    head, _branch = _git_repo(repo)
    assert hw_run.main([
        "task", "--agent", "glm-pi", "--task-mode", "implementation",
        "--workdir", str(repo), "правь",
    ]) == 0
    job = next((tmp_path / "jobs").glob("job-*"))
    result = read(job, "result.json")
    assert result["head_start"] == head
    assert result["head_end"] != head
    assert result["head_end"] == _git(repo, "rev-parse", "HEAD")


def test_head_fields_null_outside_git(plain_env, tmp_path):
    """Папка без git: поля null, задание идёт как шло."""
    fake(plain_env, "pi", _pi_says("ок"))
    plain = tmp_path / "plain"
    plain.mkdir()
    assert hw_run.main([
        "task", "--agent", "glm-pi", "--task-mode", "review",
        "--workdir", str(plain), "смотри",
    ]) == 0
    job = next((tmp_path / "jobs").glob("job-*"))
    result = read(job, "result.json")
    assert result["head_start"] is None and result["branch"] is None


def test_head_info_is_one_git_call_with_two_second_timeout(monkeypatch, tmp_path):
    """Возврат 1 Codex: один вызов git с таймаутом 2 с вместо двух по 5 с — наблюдение
    один таймаут 2 с на работу git (создание процесса — в потоке _HeadShot)."""
    calls = []

    def slow_git(cwd, *args, timeout_s=10.0):
        calls.append((args, timeout_s))
        time.sleep(0.3)
        return "abc123def456\nfeat/branch\n"

    monkeypatch.setattr(hw_run, "_git_read", slow_git)
    started = time.monotonic()
    head, branch = hw_run._head_info(tmp_path)
    assert time.monotonic() - started < 1.0  # один медленный вызов, не два
    assert (head, branch) == ("abc123def456", "feat/branch")
    assert calls == [(("rev-parse", "HEAD", "--abbrev-ref", "HEAD"), 2.0)]

    calls.clear()
    monkeypatch.setattr(hw_run, "_git_read",
                        lambda cwd, *a, timeout_s=10.0: "abc123def456\nHEAD\n")
    assert hw_run._head_info(tmp_path) == ("abc123def456", None)  # detached: ветки нет


def test_slow_git_does_not_delay_job_start(plain_env, tmp_path, monkeypatch):
    """Возврат 2 Codex: медленный git не сдвигает старт задания: снимок head_start —
    фоновый поток, ребёнок стартует без ожидания наблюдения (дельта старта < 0.1 с
    против того же задания с обычным git)."""
    stamp = tmp_path / "wt" / "child-start-ms"

    def run_job_and_child_delay() -> float:
        fake(plain_env, "pi", f'date +%s%3N > "{stamp}"\n' + _pi_says("готово"))
        workdir = tmp_path / "wt"
        workdir.mkdir(exist_ok=True)
        (workdir / "seed.txt").write_text("seed\n", encoding="utf-8")
        epoch0 = time.time()
        assert hw_run.main(["task", "--agent", "glm-pi", "--task-mode", "implementation",
                            "--workdir", str(workdir), "правь"]) == 0
        return int(stamp.read_text(encoding="utf-8")) / 1000 - epoch0

    baseline = run_job_and_child_delay()

    def crawling(cwd, timeout_s=2.0):
        time.sleep(3)
        return None, None

    monkeypatch.setattr(hw_run, "_head_info", crawling)
    slow = run_job_and_child_delay()
    assert slow - baseline < 0.1, f"медленный git задержал старт на {slow - baseline:.3f} с"


def test_label_is_field_not_task_id(plain_env, tmp_path, monkeypatch):
    """Возврат 1 Codex: метка — поле label в status/result (наблюдение), task_id
    остаётся None: две сессии с одной меткой не мешают друг другу. Чужой формату
    метки в журнал не попадает."""
    monkeypatch.setenv("HW_RUN_LABEL", "audit-p7")
    fake(plain_env, "pi", _pi_says("ок"))
    plain = tmp_path / "plain"
    plain.mkdir()
    assert hw_run.main([
        "task", "--agent", "glm-pi", "--task-mode", "review",
        "--workdir", str(plain), "смотри",
    ]) == 0
    job = next((tmp_path / "jobs").glob("job-*"))
    result = read(job, "result.json")
    status = read(job, "status.json")
    assert result["label"] == "audit-p7" and result["task_id"] is None
    assert status["label"] == "audit-p7"

    monkeypatch.setenv("HW_RUN_LABEL", "плохая метка!")
    assert hw_run.main([
        "task", "--agent", "glm-pi", "--task-mode", "review",
        "--workdir", str(plain), "смотри ещё",
    ]) == 0
    second = [j for j in (tmp_path / "jobs").glob("job-*") if j != job][0]  # префикс секунды общий
    assert read(second, "result.json")["label"] is None
    job = next((tmp_path / "jobs").glob("job-*"))
    result = read(job, "result.json")
    assert result["head_start"] is None
    assert result["head_end"] is None
    assert result["branch"] is None


def test_child_env_carries_job_id(plain_env, tmp_path):
    """Ребёнок знает своё задание: HW_RUN_JOB_ID в окружении агента (аудит П7, п. 3)."""
    envout = tmp_path / "envout.txt"
    fake(plain_env, "pi", f'echo -n "$HW_RUN_JOB_ID" > "{envout}"\n' + _pi_says("ок"))
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "seed.txt").write_text("seed\n", encoding="utf-8")
    assert hw_run.main([
        "task", "--agent", "glm-pi", "--workdir", str(workdir),
        "--task-mode", "implementation", "правь",
    ]) == 0
    job = next((tmp_path / "jobs").glob("job-*"))
    assert envout.read_text(encoding="utf-8") == read(job, "result.json")["job_id"]


def test_headshot_thread_start_failure_gives_empty_fields(monkeypatch, tmp_path):
    """Возврат 3 Codex: поток снимка не завёлся — поля пустые, без исключения."""
    import threading

    def boom(self):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(threading.Thread, "start", boom)
    shot = hw_run._HeadShot(tmp_path)
    assert shot.value() == (None, None)
    assert shot.start_fields("abc\n", wait=True) == ("abc", None)


def test_head_start_is_sha_before_start_not_late_thread_read(monkeypatch, tmp_path):
    """Возврат 3 Codex: поток ответил уже после смены HEAD (a→b) — head_start берётся
    из чтения ДО старта (a), ветка от чужого SHA не пишется."""
    import threading
    gate = threading.Event()

    def late_head(_cwd):
        gate.wait(2)
        return "b" * 40, "main"
    monkeypatch.setattr(hw_run, "_head_info", late_head)
    shot = hw_run._HeadShot(tmp_path)
    gate.set()
    assert shot.start_fields("a" * 40 + "\n", wait=True) == ("a" * 40, None)
    same = hw_run._HeadShot(tmp_path)
    assert same.start_fields("b" * 40, wait=True) == ("b" * 40, "main")


def test_finalization_waits_only_for_end_snapshot(monkeypatch, tmp_path):
    """Возврат 5 Codex: в финализации одно ожидание — снимок конца (≤ 2,5 с);
    снимок начала не ждётся повторно, даже если его поток всё ещё висит."""
    import threading
    hang = threading.Event()
    monkeypatch.setattr(hw_run, "_head_info", lambda _cwd: (hang.wait(10), (None, None))[1])
    start = hw_run._HeadShot(tmp_path)
    t0 = time.monotonic()
    assert start.start_fields("a" * 40) == ("a" * 40, None)
    assert time.monotonic() - t0 < 0.1
    hang.set()
