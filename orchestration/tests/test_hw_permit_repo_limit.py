"""Очередь CI: любой свободный слот вида tests и лимит на репозиторий.

Все проверки идут на подложном HW_PERMIT_DIR. Держатели и ждущие других
репозиториев изображаются записями с живым pid (свой процесс) и flock на слоте.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import importlib.util
import json
import os
import select
import signal
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MODULE = REPO / "orchestration" / "hw_permit.py"
OLD_SHA = "d9e4ef9"  # main до этой задачи: записи без repo/run, один слот у CI
OLD_COPY_SHA256 = "1ed09dbc9ee6cdf34bc787bf6c2612bd9f916b0cecef5c89d563c95ffd82aab5"
SYNTHETIC_RESOURCES = {
    "mem_ok": True, "cpu_ok": True, "load_ok": True,
    "load1": 0, "cores": 8, "available_mb": 10000, "cpu_psi": 0,
}


def _load(path: Path = MODULE, name: str = "hw_permit_repo_limit"):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def hw(tmp_path, monkeypatch):
    for var in ("HW_PERMIT_HELD", "GITHUB_ACTIONS", "GITHUB_REPOSITORY", "GITHUB_RUN_ID",
                "HW_PERMIT_PRIORITY", "HW_PERMIT_SLOTS_TESTS", "HW_PERMIT_REPO_LIMIT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    mod = _load()
    monkeypatch.setattr(mod, "resources", lambda kind=None: SYNTHETIC_RESOURCES.copy())
    mod.SLOT_DIR.mkdir(parents=True)
    return mod


@pytest.fixture()
def fds():
    opened = []
    yield opened
    for fd in opened:
        os.close(fd)


def _ci(monkeypatch, repo=None, run=None):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    if repo is None:
        monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    else:
        monkeypatch.setenv("GITHUB_REPOSITORY", repo)
    if run is None:
        monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    else:
        monkeypatch.setenv("GITHUB_RUN_ID", run)


def _hold(mod, fds, index, repo=None, run=None, pid=None, kind="tests"):
    """Занять слот чужим держателем: flock + запись (repo/run — если заданы)."""
    fd = os.open(mod._slot_path(kind, index), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    fds.append(fd)
    rec = {"cmd": "чужой pytest", "kind": kind, "slot": index, "pid": pid or os.getpid(),
           "cwd": "/x", "started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    if repo:
        rec["repo"] = repo
    if run:
        rec["run"] = run
    mod._write_json(mod._holder_path(kind, index), rec)
    return fd


def _wait_rec(mod, name, repo=None, run=None, priority="ci", pid=None, kind="tests",
              identity=True):
    """Запись ждущего. По умолчанию с подтверждённой идентичностью процесса (boot_id и
    pid_start из /proc); identity=False — запись старого кода без этих полей."""
    wdir = mod._waiters_dir(kind)
    wdir.mkdir(parents=True, exist_ok=True)
    rec = {"cmd": "ждущий", "kind": kind, "priority": priority, "pid": pid or os.getpid(),
           "cwd": "/x", "started": "2026-11-04T10:00:00+0000"}
    if repo:
        rec["repo"] = repo
    if run:
        rec["run"] = run
    fields = mod._read_stat_fields(rec["pid"]) if identity else None
    if fields is not None:  # у мёртвого pid идентичности нет
        rec["boot_id"] = mod._boot_id()
        rec["pid_start"] = int(fields[mod._STARTTIME_IDX])
    path = wdir / f"{name}.json"
    mod._write_json(path, rec)
    return path


def _try(mod, timeout=0.05):
    """(index | None): None, если слот не получен за timeout."""
    try:
        fd, index = mod.acquire("tests", ["pytest"], timeout_s=timeout, sleep=lambda _: None)
    except mod.PermitTimeout:
        return None
    mod.release("tests", index, fd)
    return index


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


# --- п.1: любой свободный слот -------------------------------------------------


def test_default_tests_slots_still_three(hw):
    assert hw.SLOTS["tests"] == 3


def test_other_repo_holds_slot0_agents_gets_slot1(hw, fds, monkeypatch):
    _hold(hw, fds, 0, repo="example/storefront", run="1")
    _ci(monkeypatch, "example/agents", "2")
    assert _try(hw) == 1


def test_old_record_without_fields_holds_slot0_ci_gets_slot1(hw, fds, monkeypatch):
    _hold(hw, fds, 0)  # запись без repo/run, как у раннеров со старой копией
    _ci(monkeypatch, "example/agents", "2")
    assert _try(hw) == 1


def test_all_slots_busy_ci_waits(hw, fds, monkeypatch):
    for i in range(3):
        _hold(hw, fds, i, repo=f"example/r{i}", run="1")
    _ci(monkeypatch, "example/agents", "2")
    assert _try(hw) is None


# --- п.2: поля repo и run в записях --------------------------------------------


def test_holder_and_waiter_records_carry_repo_and_run(hw, monkeypatch):
    _ci(monkeypatch, "example/agents", "77")
    waiter = hw._wait_here("tests", ["x"])
    data = json.loads(waiter.read_text(encoding="utf-8"))
    assert data["repo"] == "example/agents" and data["run"] == "77"
    waiter.unlink()
    fd, index = hw.acquire("tests", ["x"])
    try:
        holder = json.loads(hw._holder_path("tests", index).read_text(encoding="utf-8"))
        assert holder["repo"] == "example/agents" and holder["run"] == "77"
    finally:
        hw.release("tests", index, fd)


def test_records_without_repo_env_have_no_new_fields(hw):
    waiter = hw._wait_here("tests", ["x"])
    data = json.loads(waiter.read_text(encoding="utf-8"))
    assert "repo" not in data and "run" not in data


# --- п.3: лимит на репозиторий -------------------------------------------------


@pytest.mark.parametrize("value,expected", [("1", 1), ("invalid", 2), ("0", 2), ("-1", 2), ("2", 2)])
def test_repo_limit_config(hw, monkeypatch, value, expected):
    monkeypatch.setenv("HW_PERMIT_REPO_LIMIT", value)
    assert _load().REPO_LIMIT == expected


@pytest.mark.parametrize("limit,runs,candidate,blocked", [
    (1, ["1"], "2", True),
    (1, ["1", "2"], "1", True),
    (1, ["1", "1"], "2", True),
    (1, ["1", "1"], "1", False),
    (2, ["1"], "2", False),
    (2, ["1", "2"], "1", True),
    (2, ["1", "1"], "2", True),
    (2, ["1", "1"], "1", False),
])
def test_repo_limit_counts_all_same_repo_holders(hw, monkeypatch, limit, runs, candidate, blocked):
    monkeypatch.setattr(hw, "REPO_LIMIT", limit)
    holders = [{"repo": "example/a", "run": run} for run in runs]
    assert hw._repo_blocked("example/a", candidate, holders) is blocked


@pytest.mark.parametrize("limit,expected", [(1, 2), (2, 2)])
def test_prospective_holders_count_same_run_too(hw, monkeypatch, limit, expected):
    monkeypatch.setattr(hw, "REPO_LIMIT", limit)
    for i, run in enumerate(("1", "2", "1")):
        path = _wait_rec(hw, str(i), repo="example/a", run=run)
        os.utime(path, (i + 1, i + 1))
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == expected


def test_two_urgent_waiters_count_once(hw):
    for i in range(2):
        path = _wait_rec(hw, str(i), repo=f"example/{i}", run="1")
        record = json.loads(path.read_text(encoding="utf-8"))
        record["urgent"] = True
        hw._write_json(path, record)
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 1


def test_same_run_waits_when_other_run_fills_limit(hw, fds, monkeypatch):
    _hold(hw, fds, 0, repo="example/agents", run="1")
    _hold(hw, fds, 1, repo="example/agents", run="2")
    blocked = _wait_rec(hw, "blocked", repo="example/agents", run="1")
    os.utime(blocked, (1, 1))
    _ci(monkeypatch, "example/agents", "1")
    assert _try(hw) is None
    _ci(monkeypatch, "example/other", "4")
    assert _try(hw) == 2


def test_third_run_waits_other_repo_gets_slot(hw, fds, monkeypatch):
    _hold(hw, fds, 0, repo="example/agents", run="1")
    _hold(hw, fds, 1, repo="example/agents", run="2")
    blocked = _wait_rec(hw, "blocked", repo="example/agents", run="3")
    os.utime(blocked, (1, 1))
    _ci(monkeypatch, "example/agents", "3")
    assert _try(hw) is None
    _ci(monkeypatch, "example/other", "4")
    assert _try(hw) == 2


def test_two_waiting_runs_are_admissible_at_default_limit(hw):
    _wait_rec(hw, "first", repo="example/agents", run="1")
    _wait_rec(hw, "second", repo="example/agents", run="2")
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 2


def test_default_second_run_of_same_repo_goes(hw, fds, monkeypatch):
    _hold(hw, fds, 0, repo="example/agents", run="1")
    _ci(monkeypatch, "example/agents", "2")
    assert _try(hw) == 1


def test_second_run_of_same_repo_waits(hw, fds, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    _hold(hw, fds, 0, repo="example/agents", run="1")
    _ci(monkeypatch, "example/agents", "2")
    assert _try(hw) is None  # слоты 1 и 2 свободны, но репозиторий уже занят


def test_limit_message_names_the_reason(hw, fds, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    _hold(hw, fds, 0, repo="example/agents", run="1")
    _ci(monkeypatch, "example/agents", "2")
    with pytest.raises(hw.PermitTimeout) as excinfo:
        hw.acquire("tests", ["pytest"], timeout_s=0.05, sleep=lambda _: None)
    assert "лимит репозитория" in str(excinfo.value)


def test_other_repo_goes_next_to_a_busy_repo(hw, fds, monkeypatch):
    _hold(hw, fds, 0, repo="example/agents", run="1")
    _ci(monkeypatch, "example/storefront", "9")
    assert _try(hw) == 1


def test_other_job_of_same_run_goes(hw, fds, monkeypatch):
    _hold(hw, fds, 0, repo="example/agents", run="1")
    _ci(monkeypatch, "example/agents", "1")
    assert _try(hw) == 1


def test_waiter_on_repo_limit_does_not_block_another_repo(hw, fds, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    _hold(hw, fds, 0, repo="example/agents", run="1")
    blocked = _wait_rec(hw, "b1", repo="example/agents", run="2")
    _ci(monkeypatch, "example/storefront", "9")
    waiter = hw._wait_here("tests", ["x"])
    try:
        # блокированный стоял бы раньше по времени и считался бы впереди
        os.utime(blocked, (1, 1))
        assert hw._ahead("tests", waiter) == 0
    finally:
        waiter.unlink()
    assert _try(hw) == 1


def test_unblocked_earlier_ci_waiter_still_counts_ahead(hw, fds, monkeypatch):
    _hold(hw, fds, 0, repo="example/agents", run="1")
    free_one = _wait_rec(hw, "f1", repo="example/other", run="5")
    _ci(monkeypatch, "example/storefront", "9")
    waiter = hw._wait_here("tests", ["x"])
    try:
        os.utime(free_one, (1, 1))
        assert hw._ahead("tests", waiter) == 1
    finally:
        waiter.unlink()


def test_unknown_repo_never_blocks_and_is_never_limited(hw, fds, monkeypatch):
    _hold(hw, fds, 0, repo="example/agents", run="1")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")  # CI без GITHUB_REPOSITORY
    assert _try(hw) == 1
    fd, index = hw.acquire("tests", ["unknown repo"])  # держим слот без repo
    try:
        _ci(monkeypatch, "example/agents", "1")
        assert hw._read_holder("tests", index).get("repo") is None
        assert _try(hw) == 2  # держатель без repo не блокирует по лимиту
    finally:
        hw.release("tests", index, fd)


def test_local_run_is_not_limited_by_repo(hw, fds):
    _hold(hw, fds, 0, repo="example/agents", run="1")
    assert _try(hw) == 1


def test_limit_is_checked_only_for_tests_kind(hw, fds, monkeypatch):
    _hold(hw, fds, 0, repo="example/agents", run="1", kind="lane")
    _ci(monkeypatch, "example/agents", "2")
    fd, index = hw.acquire("lane", ["lane"], timeout_s=0.05, sleep=lambda _: None)
    try:
        assert index == 1
    finally:
        hw.release("lane", index, fd)


def test_admission_lock_serialises_same_repo_runs(hw, monkeypatch):
    """Проверка чужих держателей и запись себя идут под общим замком вида."""
    _ci(monkeypatch, "example/agents", "1")
    with hw._repo_admission("tests", 0) as allowed:
        assert allowed
        other = os.open(hw.SLOT_DIR / "tests.admission", os.O_RDWR)
        try:
            with pytest.raises(OSError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(other)


# --- п.4: уступка локального ----------------------------------------------------


def test_local_yields_when_free_places_not_more_than_admissible_ci(hw, fds):
    _hold(hw, fds, 0, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    _wait_rec(hw, "c1", repo="example/c", run="1")  # один пускаемый CI, одно место
    assert _try(hw) is None


def test_local_goes_when_ci_waiter_hit_its_repo_limit(hw, fds, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    _hold(hw, fds, 0, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    _wait_rec(hw, "c1", repo="example/a", run="2")  # упёрся в лимит a
    assert _try(hw) == 2


def test_local_goes_when_more_free_places_than_admissible_ci(hw, fds):
    _hold(hw, fds, 0, repo="example/a", run="1")
    _wait_rec(hw, "c1", repo="example/c", run="1")  # свободно 2 места, пускаем 1
    assert _try(hw) == 1


def test_two_runs_of_one_repo_waiting_count_as_one_admissible(hw, fds, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    _hold(hw, fds, 0, repo="example/a", run="1")
    _wait_rec(hw, "c1", repo="example/c", run="1")
    _wait_rec(hw, "c2", repo="example/c", run="2")  # один репозиторий: пустить можно один прогон
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 1
    assert _try(hw) == 1


def test_jobs_of_one_run_waiting_count_each(hw, fds):
    _wait_rec(hw, "c1", repo="example/c", run="1")
    _wait_rec(hw, "c2", repo="example/c", run="1")
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 2


# --- п.5: старые записи, status ------------------------------------------------


def test_status_survives_old_and_new_records(hw, fds, capsys):
    _hold(hw, fds, 0)  # старая запись
    _hold(hw, fds, 1, repo="example/agents", run="3")
    _wait_rec(hw, "w1")
    _wait_rec(hw, "w2", repo="example/agents", run="4")
    assert hw.cmd_status() == 0
    out = capsys.readouterr().out
    assert "example/agents" in out and "любой свободный" in out
    assert "из 3" in out and "слот 0" not in out.split("для CI/run_tests")[1].splitlines()[0]
    assert hw.cmd_status(json_output=True) == 0
    assert json.loads(capsys.readouterr().out)["kinds"]["tests"]["ci_job_slots"] == 3


def test_malformed_fields_do_not_crash(hw, fds, monkeypatch):
    _hold(hw, fds, 0)
    holder = json.loads(hw._holder_path("tests", 0).read_text(encoding="utf-8"))
    holder.update(repo=["список"], run={"x": 1})
    hw._write_json(hw._holder_path("tests", 0), holder)
    _wait_rec(hw, "w1")
    waiter = json.loads((hw._waiters_dir("tests") / "w1.json").read_text(encoding="utf-8"))
    waiter.update(repo=7, run=None)
    hw._write_json(hw._waiters_dir("tests") / "w1.json", waiter)
    _ci(monkeypatch, "example/agents", "1")
    assert _try(hw) == 1
    assert hw.cmd_status() == 0


# --- п.6: освобождение ---------------------------------------------------------


def test_slot_is_available_again_after_holder_dies(hw, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    script = (
        "import importlib.util, time\n"
        f"spec = importlib.util.spec_from_file_location('h', {str(MODULE)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        # A fresh interpreter does not inherit the fixture's monkeypatch.
        f"m.resources = lambda kind=None: {SYNTHETIC_RESOURCES!r}\n"
        "fd, i = m.acquire('tests', ['test holder'])\n"
        "print(i, end='', flush=True)\n"
        "time.sleep(60)\n"
    )
    env = dict(os.environ, GITHUB_REPOSITORY="example/agents", GITHUB_RUN_ID="1",
               GITHUB_ACTIONS="true")
    holder = subprocess.Popen([sys.executable, "-c", script], env=env, stdout=subprocess.PIPE)
    try:
        readable, _, _ = select.select([holder.stdout], [], [], 10)
        assert readable, "holder did not report its slot within 10 seconds"
        assert holder.stdout.read(1) == b"0"
        _ci(monkeypatch, "example/agents", "2")
        assert _try(hw) is None  # The live holder blocks the second run.
        holder.kill()
        assert holder.wait(timeout=5) == -signal.SIGKILL
        assert _try(hw) == 0  # The dead holder no longer blocks admission.
    finally:
        holder.stdout.close()
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)


def test_dead_waiter_is_not_counted(hw, fds):
    _hold(hw, fds, 0, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    path = _wait_rec(hw, "d1", repo="example/c", run="1", pid=_dead_pid())
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 0
    assert _try(hw) == 2  # мёртвый ждущий место не занимает


def test_dead_holder_of_same_run_frees_the_slot(hw, monkeypatch):
    """Перезапуск с тем же GITHUB_RUN_ID — тот же run; если его держатель мёртв, слот берётся обычным образом."""
    hw._write_json(hw._holder_path("tests", 0), {
        "cmd": "умерший", "kind": "tests", "slot": 0, "pid": _dead_pid(), "cwd": "/x",
        "started": "2026-11-04T10:00:00+0000", "repo": "example/agents", "run": "1"})
    _ci(monkeypatch, "example/agents", "1")
    assert _try(hw) == 0
    assert hw._read_holder("tests", 0) is None  # мёртвая запись очищена


# --- ревью круг 1 ---------------------------------------------------------------


def test_stuck_admission_lock_does_not_bypass_timeout(hw, monkeypatch):
    """P2-1: замок допуска занят зависшим держателем: acquire не виснет, а уходит в PermitTimeout,
    слот при этом свободен и дескриптор закрыт."""
    _ci(monkeypatch, "example/agents", "1")
    lock = os.open(hw.SLOT_DIR / "tests.admission", os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        before = set(os.listdir("/proc/self/fd"))
        started = time.monotonic()
        def expired(signum, frame):
            raise AssertionError("admission lock blocked beyond test deadline")

        previous = signal.signal(signal.SIGALRM, expired)
        timer_started = time.monotonic()
        old_timer = signal.setitimer(signal.ITIMER_REAL, 5)
        try:
            with pytest.raises(hw.PermitTimeout):
                hw.acquire("tests", ["pytest"], timeout_s=0.3)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
            remaining = max(old_timer[0] - (time.monotonic() - timer_started), 0.000001) if old_timer[0] else 0
            signal.setitimer(signal.ITIMER_REAL, remaining, old_timer[1])
        assert time.monotonic() - started < 5
        probe = os.open(hw._slot_path("tests", 0), os.O_RDWR)
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # слот не удержан
        finally:
            os.close(probe)
        assert len(os.listdir("/proc/self/fd")) <= len(before) + 1  # +1: замок теста; дескриптор слота закрыт
    finally:
        os.close(lock)
    assert _try(hw) == 0


def test_stuck_admission_lock_preserves_existing_timer(hw, monkeypatch):
    started = time.monotonic()
    handler = signal.getsignal(signal.SIGALRM)
    original = signal.setitimer(signal.ITIMER_REAL, 60)
    try:
        test_stuck_admission_lock_does_not_bypass_timeout(hw, monkeypatch)
        remaining, interval = signal.getitimer(signal.ITIMER_REAL)
        assert abs(remaining - (60 - (time.monotonic() - started))) < 0.5
        assert interval == 0
        assert signal.getsignal(signal.SIGALRM) == handler
    finally:
        remaining = max(original[0] - (time.monotonic() - started), 0.000001) if original[0] else 0
        signal.setitimer(signal.ITIMER_REAL, remaining, original[1])


def test_slot_released_when_writing_holder_fails(hw, monkeypatch):
    _ci(monkeypatch, "example/agents", "1")

    real = hw._write_json

    def boom(path, data):
        if path.parent == hw.SLOT_DIR:  # запись держателя; запись ждущего лежит глубже
            raise OSError("диск")
        real(path, data)

    monkeypatch.setattr(hw, "_write_json", boom)
    with pytest.raises(OSError):
        hw.acquire("tests", ["pytest"], timeout_s=1)
    monkeypatch.setattr(hw, "_write_json", real)
    probe = os.open(hw._slot_path("tests", 0), os.O_RDWR)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(probe)


def test_stale_record_with_reused_pid_does_not_block(hw, monkeypatch):
    """P2-2: запись старого прогона, слот не удержан, pid теперь чужой живой процесс."""
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        hw._write_json(hw._holder_path("tests", 2), {
            "cmd": "старый", "kind": "tests", "slot": 2, "pid": stranger.pid, "cwd": "/x",
            "started": "2026-11-04T10:00:00+0000", "repo": "example/agents", "run": "1"})
        _ci(monkeypatch, "example/agents", "2")
        assert _try(hw) == 0
    finally:
        stranger.kill()
        stranger.wait()


def _orphan_survives_reap(hw, monkeypatch):
    """Группа не гаснет при очистке (не отвечает на сигналы): запись остаётся блокирующей."""
    monkeypatch.setattr(hw, "_terminate_record", lambda rec, kind, index: hw.GroupState(
        "busy", "группа не гаснет", (), False))


def test_orphan_group_record_still_blocks(hw, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    """P2-2: защита сиротской группы сохраняется: держатель мёртв, слот не удержан, но его
    группа процессов жива."""
    group = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    try:
        rec = {"cmd": "сирота", "kind": "tests", "slot": 2, "pid": _dead_pid(), "cwd": "/x",
               "started": "2026-11-04T10:00:00+0000", "repo": "example/agents", "run": "1"}
        rec.update(hw._group_identity(group.pid))
        hw._write_json(hw._holder_path("tests", 2), rec)
        _orphan_survives_reap(hw, monkeypatch)
        _ci(monkeypatch, "example/agents", "2")
        assert _try(hw) is None
    finally:
        group.kill()
        group.wait()


@pytest.mark.parametrize("dead", [True, False])
def test_unknown_group_remains_repo_holder(hw, monkeypatch, dead):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    hw._write_json(hw._holder_path("tests", 2), {
        "kind": "tests", "slot": 2, "pid": _dead_pid() if dead else os.getpid(),
        "repo": "example/agents", "run": "1"})
    unknown = hw.GroupState("unknown", "not proven empty", (), False)
    monkeypatch.setattr(hw, "_record_group_state", lambda rec, *args: unknown if rec else None)
    monkeypatch.setattr(hw, "_terminate_record", lambda *args: unknown)
    holder = hw._read_holder("tests", 2)
    assert holder is not None
    if dead:
        assert holder["group_status"] == "unknown"
    holders = hw._live_holders("tests")
    assert len(holders) == 1 and holders[0]["group_status"] == "unknown"
    _ci(monkeypatch, "example/agents", "2")
    assert _try(hw) is None


def test_orphan_group_with_reused_holder_pid_still_blocks(hw, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    """Круг 3, п.1: держатель погиб без cleanup_pending, его pid занят чужим живым процессом,
    а группа ещё работает. Соседний прогон того же репозитория слот не получает."""
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    group = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    try:
        rec = {"cmd": "сирота", "kind": "tests", "slot": 2, "pid": stranger.pid, "cwd": "/x",
               "started": "2026-11-04T10:00:00+0000", "repo": "example/agents", "run": "1"}
        rec.update(hw._group_identity(group.pid))
        hw._write_json(hw._holder_path("tests", 2), rec)
        _orphan_survives_reap(hw, monkeypatch)
        _ci(monkeypatch, "example/agents", "2")
        assert [h["slot"] for h in hw._live_holders("tests")] == [2]
        assert _try(hw) is None
    finally:
        group.kill()
        group.wait()
        stranger.kill()
        stranger.wait()


def _orphan_in_slot2(hw, group):
    rec = {"cmd": "сирота", "kind": "tests", "slot": 2, "pid": _dead_pid(), "cwd": "/x",
           "started": "2026-11-04T10:00:00+0000", "repo": "example/agents", "run": "1"}
    rec.update(hw._group_identity(group.pid))
    hw._write_json(hw._holder_path("tests", 2), rec)


def _group_dies_on_terminate(hw, monkeypatch, group):
    """Гашение группы без pidfd: на интерпретаторах без os.pidfd_open (uv cpython на раннере)
    настоящая очистка сироты по замыслу отказывает, а эти тесты проверяют порядок допуска,
    не механизм сигналов (он покрыт в test_hw_permit_cancel_tree). Группу гасит сам тест."""
    def terminate(rec, kind, index):
        os.killpg(group.pid, 9)
        group.wait(timeout=10)
        return hw.GroupState("empty", "группа пуста", (), False)

    monkeypatch.setattr(hw, "_terminate_record", terminate)


def _spy_reap(hw, monkeypatch):
    calls = []
    real = hw._reap_orphan

    def spy(kind, index):
        calls.append(index)
        return real(kind, index)

    monkeypatch.setattr(hw, "_reap_orphan", spy)
    return calls


def test_orphan_in_older_slot_is_reaped_and_run_gets_a_slot(hw, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    """Круг 4, п.2: слоты 0 и 1 свободны, сирота в слоте 2 того же репозитория. Раньше очистка шла
    только для выбранного слота (вызовы [0, 0, 0, 0]) и сирота держала репозиторий бессрочно."""
    group = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    try:
        _orphan_in_slot2(hw, group)
        _group_dies_on_terminate(hw, monkeypatch, group)
        calls = _spy_reap(hw, monkeypatch)
        _ci(monkeypatch, "example/agents", "2")
        assert _try(hw, timeout=30) == 0  # успех возвращается сразу; запас только против нагрузки
        assert 2 in calls
        assert group.wait(timeout=10) is not None
        assert not hw._holder_path("tests", 2).exists()
    finally:
        if group.poll() is None:
            group.kill()
            group.wait()


def test_slow_reap_past_deadline_still_gives_the_slot(hw, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    """Очистка сироты в нагруженной CI заняла весь срок ожидания (на раннере agents-2 набор шёл
    в 4 раза дольше, чем у разработчика): слот освободился, но круг кончился за сроком, и заявка
    падала по таймауту. После успешной очистки даём ещё один круг."""
    group = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    try:
        _orphan_in_slot2(hw, group)
        _group_dies_on_terminate(hw, monkeypatch, group)
        real = hw._reap_orphan

        def slow(kind, index):
            if index == 2:
                time.sleep(1.5)  # дольше срока ожидания в 1 с
            return real(kind, index)

        monkeypatch.setattr(hw, "_reap_orphan", slow)
        _ci(monkeypatch, "example/agents", "2")
        assert _try(hw, timeout=1) == 0
        assert not hw._holder_path("tests", 2).exists()
    finally:
        if group.poll() is None:
            group.kill()
            group.wait()


def test_orphan_in_older_slot_with_unknown_state_is_not_freed(hw, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    group = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    try:
        _orphan_in_slot2(hw, group)
        monkeypatch.setattr(hw, "_terminate_record", lambda rec, kind, index: hw.GroupState(
            "unknown", "не доказано", (), False))
        _ci(monkeypatch, "example/agents", "2")
        assert _try(hw) is None
        assert hw._holder_path("tests", 2).exists()
        assert group.poll() is None
    finally:
        group.kill()
        group.wait()


def test_orphan_in_older_slot_with_busy_lock_waits_next_round(hw, fds, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    """Замок слота сироты занят: не ждём под ним, это просто следующий круг ожидания."""
    group = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    try:
        _orphan_in_slot2(hw, group)
        fd = os.open(hw._slot_path("tests", 2), os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        fds.append(fd)
        calls = _spy_reap(hw, monkeypatch)
        _ci(monkeypatch, "example/agents", "2")
        assert _try(hw) is None
        assert 2 not in calls and group.poll() is None
    finally:
        group.kill()
        group.wait()


def _stale_waiter_with_foreign_pid(hw, stranger_pid):
    path = _wait_rec(hw, "old", repo="example/c", run="1", pid=stranger_pid)
    data = json.loads(path.read_text(encoding="utf-8"))
    fields = hw._read_stat_fields(stranger_pid)
    data["boot_id"] = hw._boot_id()
    data["pid_start"] = int(fields[hw._STARTTIME_IDX]) + 1  # запись другого процесса с тем же pid
    hw._write_json(path, data)
    return path


def test_stale_ci_waiter_with_reused_pid_does_not_make_local_yield(hw, fds):
    """Круг 3, п.2: запись ждущего CI осталась после аварии, её pid занят чужим процессом."""
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        _hold(hw, fds, 0, repo="example/a", run="1")
        _hold(hw, fds, 1, repo="example/b", run="1")
        path = _stale_waiter_with_foreign_pid(hw, stranger.pid)
        assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 0
        assert _try(hw) == 2
        assert [w["pid"] for w in hw._waiters("tests")] == []
        assert not path.exists()  # status чистит такую запись
    finally:
        stranger.kill()
        stranger.wait()


def test_live_ci_waiter_with_matching_identity_still_counts(hw, fds):
    """Подтверждённая идентичность (оба поля верны и совпадают с /proc): локальный уступает."""
    _hold(hw, fds, 0, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    _wait_rec(hw, "me", repo="example/c", run="1")
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 1
    assert _try(hw) is None


def test_old_waiter_record_without_identity_never_makes_local_yield(hw, fds):
    """Круг 4, п.1: запись старого кода без полей идентичности подтвердить нельзя. Уступка лишь
    приоритет (CI получит слот и в своей очереди), поэтому локальный не уступает, но и запись
    status не вычищает вслепую."""
    _hold(hw, fds, 0, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    path = _wait_rec(hw, "old", repo="example/c", run="1", identity=False)
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 0
    assert _try(hw) == 2
    assert [w["pid"] for w in hw._waiters("tests")] == [os.getpid()]
    assert path.exists()


@pytest.mark.parametrize("fields", [
    {"boot_id": 7, "pid_start": 5},
    {"boot_id": None, "pid_start": 5},
    {"boot_id": "x", "pid_start": "5"},
    {"boot_id": "x", "pid_start": True},
    {"boot_id": "x", "pid_start": 5.5},
    {"boot_id": "x", "pid_start": None},
    {"boot_id": "x"},
    {"pid_start": 5},
], ids=["boot-int", "boot-none", "start-str", "start-bool", "start-float", "start-none",
        "only-boot", "only-start"])
def test_corrupt_waiter_identity_never_makes_local_yield(hw, fds, fields):
    _hold(hw, fds, 0, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    path = _wait_rec(hw, "bad", repo="example/c", run="1", identity=False)
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(fields)
    hw._write_json(path, data)
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 0
    assert _try(hw) == 2
    assert path.exists()  # повреждённое не убираем вслепую
    assert hw.cmd_status() == 0


def test_waiter_record_carries_identity(hw, monkeypatch):
    path = hw._wait_here("tests", ["pytest"])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["boot_id"] == hw._boot_id()
    assert data["pid_start"] == int(hw._read_stat_fields(os.getpid())[hw._STARTTIME_IDX])


@pytest.mark.parametrize("kind", ["lane", "review"])
def test_other_kinds_ignore_repo_logic(hw, fds, monkeypatch, kind):
    """P2-3: lane и review — как на прежнем main: любой CI-ждущий (в том числе упёршийся в лимит
    репозитория) заставляет локальный уступить, порядок очереди только по приоритету и времени."""
    _hold(hw, fds, 0, repo="example/agents", run="1", kind=kind)
    _wait_rec(hw, "c1", repo="example/agents", run="2", kind=kind)  # «упёршийся» по логике tests
    assert hw._ci_waiting(kind, hw.SLOT_DIR / "none.json") is True
    try:
        fd, index = hw.acquire(kind, ["локальный"], timeout_s=0.05, sleep=lambda _: None)
    except hw.PermitTimeout:
        index = None
    else:
        hw.release(kind, index, fd)
    assert index is None  # уступил, хотя слотов полно
    waiter = hw._wait_here(kind, ["x"])
    try:
        os.utime(hw._waiters_dir(kind) / "c1.json", (1, 1))
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        assert hw._ahead(kind, waiter) == 1  # раньше и того же приоритета
    finally:
        waiter.unlink()


def test_status_escapes_control_chars_and_truncates(hw, fds, capsys):
    _hold(hw, fds, 0, repo="evil\nинъекция\x1b[31m" + "x" * 500, run="1\r\n2")
    assert hw.cmd_status() == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\r" not in out
    assert "инъекция" in out
    for line in out.splitlines():
        assert len(line) < 400
    assert not any(line.startswith("инъекция") for line in out.splitlines())


# --- п.7: совместимость со старой копией модуля ----------------------------------


@pytest.fixture()
def old_hw(hw, tmp_path):
    """Закреплённая копия модуля до задачи; отсутствие или подмена файла это падение, не skip."""
    data = zlib.decompress(base64.b64decode("".join(OLD_COPY_B64Z)))
    assert hashlib.sha256(data).hexdigest() == OLD_COPY_SHA256, "копия модуля изменена"
    path = tmp_path / "old_hw_permit.py"
    path.write_bytes(data)
    mod = _load(path, "hw_permit_old_copy")
    mod.resources = lambda kind=None: SYNTHETIC_RESOURCES.copy()
    return mod


def test_new_code_reads_records_of_old_code(hw, old_hw, monkeypatch, capsys):
    _ci(monkeypatch, "example/agents", "2")
    old_fd, old_index = old_hw.acquire("tests", ["старый pytest"])
    try:
        assert old_index == 0
        assert "repo" not in hw._read_holder("tests", 0)
        assert _try(hw) == 1  # старый держатель не блокирует по лимиту
        assert hw.cmd_status() == 0
    finally:
        old_hw.release("tests", old_index, old_fd)


def test_old_code_reads_records_of_new_code(hw, old_hw, monkeypatch, capsys):
    _ci(monkeypatch, "example/agents", "2")
    fd, index = hw.acquire("tests", ["новый pytest"])
    waiter = hw._wait_here("tests", ["ждущий новый"])
    try:
        assert index == 0
        holder = old_hw._read_holder("tests", 0)
        assert holder["repo"] == "example/agents" and holder["pid"] == os.getpid()
        assert [w["pid"] for w in old_hw._waiters("tests")] == [os.getpid()]
        assert old_hw._ci_waiting("tests", hw.SLOT_DIR / "none.json") is True
        assert old_hw._ahead("tests", waiter) == 0
        assert old_hw.cmd_status() == 0
        old_fd, old_index = old_hw.acquire("tests", ["старый рядом"], timeout_s=0.05,
                                           sleep=lambda _: None)
        try:
            assert old_index == 1
        finally:
            old_hw.release("tests", old_index, old_fd)
    finally:
        waiter.unlink(missing_ok=True)  # старый acquire в том же процессе убрал файл с тем же pid
        hw.release("tests", index, fd)


# --- круг 5: гонка удаления записи -------------------------------------------------


def _race_new_holder_during_read(hw, fds, monkeypatch):
    """A уже прочитал запись умершего держателя слота 0; до удаления слот занимает B
    (замок + новая запись repo=X, run=1, живой pid)."""
    hw._write_json(hw._holder_path("tests", 0), {
        "cmd": "старый", "kind": "tests", "slot": 0, "pid": _dead_pid(), "cwd": "/x",
        "started": "2026-11-04T10:00:00+0000", "repo": "example/agents", "run": "0"})
    real = hw._record_group_state
    fired = []

    def interleave(rec, kind, index):
        result = real(rec, kind, index)
        if not fired and index == 0:
            fired.append(True)
            _hold(hw, fds, 0, repo="example/agents", run="1")
        return result

    monkeypatch.setattr(hw, "_record_group_state", interleave)
    return fired


def test_reader_does_not_delete_record_written_by_new_holder(hw, fds, monkeypatch):
    """Круг 5, P2: читатель без замка слота не удаляет запись, появившуюся после его чтения."""
    fired = _race_new_holder_during_read(hw, fds, monkeypatch)
    hw._read_holder("tests", 0)
    assert fired
    assert hw._read_record("tests", 0)["run"] == "1"


def test_race_does_not_let_second_run_of_repo_into_neighbour_slot(hw, fds, monkeypatch):
    monkeypatch.setattr(hw, "REPO_LIMIT", 1)
    """Круг 5, P2: при чередовании читатель A (run=2) не проходит в соседний слот."""
    fired = _race_new_holder_during_read(hw, fds, monkeypatch)
    _ci(monkeypatch, "example/agents", "2")
    assert _try(hw) is None
    assert fired


def test_dead_record_is_still_cleaned_when_slot_lock_is_free(hw):
    """Очистка мёртвой записи под неблокирующим замком слота сохраняется."""
    hw._write_json(hw._holder_path("tests", 1), {
        "cmd": "старый", "kind": "tests", "slot": 1, "pid": _dead_pid(), "cwd": "/x",
        "started": "2026-11-04T10:00:00+0000"})
    assert hw._read_holder("tests", 1) is None
    assert not hw._holder_path("tests", 1).exists()


def test_dead_record_under_held_lock_is_left_alone(hw, fds):
    """Замок слота удержан: запись не трогаем, держатель без записи не ломает допуск."""
    fd = os.open(hw._slot_path("tests", 1), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    fds.append(fd)
    hw._write_json(hw._holder_path("tests", 1), {
        "cmd": "старый", "kind": "tests", "slot": 1, "pid": _dead_pid(), "cwd": "/x",
        "started": "2026-11-04T10:00:00+0000"})
    assert hw._read_holder("tests", 1) is None
    assert hw._holder_path("tests", 1).exists()


def test_slot_with_held_lock_and_no_record_does_not_block_other_run(hw, fds, monkeypatch):
    """Слот с замком без записи (держатель между замком и записью, старый код, локальный
    запуск) репозиторий не блокирует: чужой репозиторий неизвестен, иначе два прогона в окне
    взаимно закрыли бы друг друга."""
    fd = os.open(hw._slot_path("tests", 0), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    fds.append(fd)
    _ci(monkeypatch, "example/agents", "2")
    assert _try(hw) == 1


# --- отказ открытия чужого замка слота и утечка выбранного слота ----------------


def _deny_open(monkeypatch, denied: Path):
    """os.open падает PermissionError только для одного файла замка: запуск может идти
    от любого пользователя (root читает всё), поэтому права файлов не подделываем."""
    real_open = os.open

    def fake(path, *args, **kwargs):
        if Path(path) == denied:
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", fake)


def test_lock_open_denied_counts_slot_as_held(hw, monkeypatch):
    _deny_open(monkeypatch, hw._slot_path("tests", 1))
    assert hw._slot_lock_held("tests", 1) is True


def test_acquire_survives_foreign_slot_lock_open_error(hw, fds, monkeypatch):
    other = _hold(hw, fds, 1, repo="example/storefront", run="1")
    fcntl.flock(other, fcntl.LOCK_UN)  # запись осталась, замок свободен
    _wait_rec(hw, "ci-waiter", repo="example/agents", run="2", priority="ci")
    _deny_open(monkeypatch, hw._slot_path("tests", 1))
    assert _try(hw) == 0  # исключение наружу не вышло, свободный слот 0 получен
    holders = hw._live_holders("tests")
    assert [h["slot"] for h in holders] == [1]  # замок не открыть: считаем занятым


def test_free_slots_counts_unopenable_lock_as_busy(hw, monkeypatch):
    _deny_open(monkeypatch, hw._slot_path("tests", 1))
    assert hw.free_slots("tests") == hw.SLOTS["tests"] - 1
    fd, index = hw._free_slots("tests", skip=(0,))
    try:
        assert index == 2  # слот 1 пропущен, исключения нет
    finally:
        os.close(fd)


def test_selected_slot_released_when_acquire_loop_raises(hw, monkeypatch):
    picked = []
    real = hw._free_slots

    def spy(*args, **kwargs):
        fd, index = real(*args, **kwargs)
        picked.append((fd, index))
        return fd, index

    def boom(*args, **kwargs):
        raise RuntimeError("сбой после выбора слота")

    monkeypatch.setattr(hw, "_free_slots", spy)
    monkeypatch.setattr(hw, "_ci_admissible", boom)
    _wait_rec(hw, "ci-waiter", repo="example/agents", run="2", priority="ci")
    with pytest.raises(RuntimeError, match="сбой после выбора"):
        hw.acquire("tests", ["pytest"], timeout_s=0.05, sleep=lambda _: None)
    fd, index = picked[0]
    with pytest.raises(OSError):
        os.fstat(fd)  # выбранный fd закрыт
    probe = os.open(hw._slot_path("tests", index), os.O_RDWR)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # слот снова свободен
    finally:
        os.close(probe)


# Закреплённый снимок orchestration/hw_permit.py на d9e4ef9 (zlib+base64); sha256 сверяется в old_hw.
OLD_COPY_B64Z = (
    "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"
    "AtvYtTVvfHLKz0hjPRAIzcdeZLpUS3KsTTSKim2VU4mJjv6eqkJiiSN6+5GU9YlTiUGSDg/h0S+IJj5hwnlkIlQd1yxjCCJ/sCIY"
    "EYHVksCBD1TcaqlWLKcdean26vhg/oyApnQsuxrAfmpSzSDQiXgU5fYslS+eGa+UwQ5wBpEILXZslzey84CE3hvOHepAdlBbXDlg"
    "LG5XZl2h3rjkxtzUu9wkx7N3QEY0ftin5pz1/KSz3K7nZgo6iWdjeZTDp3qWTZlSDEgKoGPdMSq7+VdRMGjWb81LNd8z2Zsx64qU"
    "SSeYeY7PfClopKMoTu6rF2sdM0+ymtTsjB0Pi4zct2uSTTxw2EMqjUTe9D0CaEIzyLsWDGIuPnLJwgTUW/+rpaZRRkT9Vj4SHY/J"
    "sJIxwjGryfZJO15IznPKCTPTT2Y+odH9z5zXkbJ+eUklVjB00bid2t3bVDwusYyu6ePJD4136pFwpSUB3VaQ5J57nUHJQ6qPso8h"
    "vdgCH03vFedSEem2t3+fQjBVPommDwzrI8WzXusgayUVBlW/pqWLg0hBYYekQaOVH++hmEJkP80BFWlD8yUx50y91cQhotCGkHnQ"
    "5hjRzplTR/qZrMq9Lallha88SOXKoLGXwJYPsu3RO2LrQ19aW0+VRwLQU+yxL3NlUYEtxx8r802O58lQTObSS1GBLFk/0xm542bR"
    "KnHbFdj/q8rdzGO9fCIpITm5lJ2xYGeVscdFLjCF8Mzkj/X/ERpWyd9oZFZkrM5atLloorXd4gW8vaDgie+rkJw9laez6+LJOKsz"
    "J2Yb62ljoEzjDhf1at7Te07Qfe4JL+P8lSMhcB179lhiIaazaGTOmAfEonzyU0yMwCNYNbHDWrNBFQsXLly8uHCdgTfKWLowJ+T8"
    "mex3WZjL8PXC681+XB90+5s5+hFP5yRBsW7ZAXWR11KygjNtcQyHoIxx82SMk1q6/G4Vzd3v9lg/MxKbiF0ZvsU/2IVbs4Of4GxT"
    "xQcp5PuY04MkM8gqiacyqHTaHRx/WsCzT1i78KIXNMWAYau59jktRDRzRNQoK0VdCUuuJCVN4g/4ZDmmoKUwI2TDOfmMufp0lqFl"
    "8FOIIoWYZJc+Mql0tKynmfYscXxSXICcvEPYP55c7ucUlq0qNzo40RjA7Fj+NC7FfmCyi2kBzT4+iyESRcnaGgUesCFyEng237ro"
    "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"
    "Ph4a5pCFlpklGuDOhqYmFwDrzswx"
)
