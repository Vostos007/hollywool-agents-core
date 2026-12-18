"""Потолок держателя слота tests (12.12.2026).

Отменённый прогон магазина держал слот tests 6,6 ч через permit() внутри pytest, ночной набор
не дождался места. Держатель без своего срока теперь завершается сам по TESTS_MAX_RUNTIME_S.
"""
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from orchestration.tests.test_hw_permit_repo_limit import (  # noqa: F401  (фикстуры)
    MODULE, _load, _try, fds, hw,
)

# Потомков сторож гасит только через pidfd; Python раннеров CI (сборка 3.13.12) его не имеет.
needs_pidfd = pytest.mark.skipif(
    not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")),
    reason="нет os.pidfd_open / signal.pidfd_send_signal: потомков сторож не трогает")

CHILD = textwrap.dedent("""
    import importlib.util, os, signal, subprocess, sys, time
    spec = importlib.util.spec_from_file_location("hw_permit_child", sys.argv[1])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.resources = lambda kind=None: {
        "mem_ok": True, "cpu_ok": True, "load_ok": True,
        "load1": 0, "cores": 8, "available_mb": 10000, "cpu_psi": 0,
    }
    mode, mark = sys.argv[2], sys.argv[5]
    if mode == "ignore-term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with mod.permit("tests"):
        if mode == "grandchild":  # воркер, который переживёт смерть контроллера
            p = subprocess.Popen(["sleep", "300"], start_new_session=True)
            open(mark, "w").write(str(p.pid))
        if mode == "fork":  # потомок без exec наследует fd слота и его flock
            pid = os.fork()
            if pid == 0:
                time.sleep(300)
                os._exit(0)
            open(mark, "w").write(str(pid))
        print("held", flush=True)
        time.sleep(float(sys.argv[3]))
    time.sleep(float(sys.argv[4]))
    print("done", flush=True)
""")


def _child(tmp_path, mode, inside, after, limit="1", grace="1", close_stderr=False):
    script = tmp_path / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    env = dict(os.environ, HW_PERMIT_TESTS_MAX_RUNTIME=limit, HW_PERMIT_KILL_GRACE_S=grace)
    for var in ("HW_PERMIT_HELD", "GITHUB_ACTIONS", "HW_PERMIT_RESERVE_MB"):
        env.pop(var, None)
    argv = [sys.executable, str(script), str(MODULE), mode, str(inside), str(after),
            str(tmp_path / "mark.pid")]
    if close_stderr:  # раннер после отмены закрыл читающий конец stderr
        read_end, write_end = os.pipe()
        proc = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=write_end, text=True)
        os.close(write_end)
        os.close(read_end)
        try:
            out, _ = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        return subprocess.CompletedProcess(argv, proc.returncode, out, "")
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)


def _gone(hw, pid, wait_s=5.0):
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline and hw._alive(pid):
        time.sleep(0.05)
    return not hw._alive(pid)


def test_hung_permit_holder_ends_itself_and_frees_slot(hw, fds, tmp_path):
    t0 = time.monotonic()
    proc = _child(tmp_path, "plain", 300, 0)
    assert time.monotonic() - t0 < 30
    assert "held" in proc.stdout and "done" not in proc.stdout
    assert "слот tests занят дольше 1 с" in proc.stderr
    assert proc.returncode != 0
    assert _try(hw) == 0  # flock снят ядром: слот свободен


def test_holder_ignoring_sigterm_is_killed_after_grace(hw, fds, tmp_path):
    t0 = time.monotonic()
    proc = _child(tmp_path, "ignore-term", 300, 0)
    assert time.monotonic() - t0 < 30
    assert proc.returncode == -9
    assert _try(hw) == 0


def test_closed_stderr_does_not_stop_the_signals(hw, fds, tmp_path):
    proc = _child(tmp_path, "plain", 300, 0, close_stderr=True)
    assert "done" not in proc.stdout and proc.returncode != 0
    assert _try(hw) == 0


@needs_pidfd
def test_descendant_that_outlives_controller_is_killed(hw, fds, tmp_path):
    proc = _child(tmp_path, "grandchild", 300, 0)
    assert proc.returncode != 0
    assert _gone(hw, int((tmp_path / "mark.pid").read_text()))
    assert _try(hw) == 0


@needs_pidfd
def test_forked_descendant_holding_the_lock_is_killed(hw, fds, tmp_path):
    proc = _child(tmp_path, "fork", 300, 0)
    assert proc.returncode != 0
    assert _gone(hw, int((tmp_path / "mark.pid").read_text()))
    assert _try(hw) == 0  # унаследованный flock снят вместе с потомком


def test_normal_exit_stops_the_ceiling(hw, fds, tmp_path):
    proc = _child(tmp_path, "plain", 0.1, 2.5)  # после выхода из permit сторож не стреляет
    assert proc.returncode == 0, proc.stderr
    assert "done" in proc.stdout and "занят дольше" not in proc.stderr


def test_stop_during_slow_message_prevents_signals(hw, monkeypatch):
    kills = []
    monkeypatch.setattr(hw.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    ceiling = hw._Ceiling("tests", 0.05)
    monkeypatch.setattr(hw, "_say_best_effort", lambda text: (ceiling.stop(), time.sleep(0.2)))
    ceiling.start()
    ceiling._thread.join(5)
    assert not ceiling._thread.is_alive()
    assert kills == []  # освобождение слота опередило выстрел: сигналов нет


def test_watchdog_start_failure_still_releases_slot(hw, fds, monkeypatch):
    def boom(self):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(hw._Ceiling, "start", boom)
    with pytest.raises(RuntimeError):
        with hw.permit("tests"):
            pass
    assert _try(hw) == 0


def test_run_without_own_limit_gets_tests_ceiling(hw, monkeypatch):
    monkeypatch.setattr(hw, "TESTS_MAX_RUNTIME_S", 1)
    t0 = time.monotonic()
    rc, admission = hw.run_result("tests", [sys.executable, "-c", "import time;time.sleep(300)"])
    assert (rc, admission) == (124, False)
    assert time.monotonic() - t0 < 30


def test_explicit_limit_wins_over_ceiling(hw, monkeypatch):
    monkeypatch.setattr(hw, "TESTS_MAX_RUNTIME_S", 1)
    rc, _ = hw.run_result("tests", [sys.executable, "-c", "import time;time.sleep(2)"],
                          max_runtime_s=30)
    assert rc == 0


def test_ceiling_from_env_and_default(monkeypatch):
    for good in ("1", "5400", "9999999"):
        monkeypatch.setenv("HW_PERMIT_TESTS_MAX_RUNTIME", good)
        assert _load(MODULE, "hw_permit_ceiling_env").TESTS_MAX_RUNTIME_S == int(good)
    for bad in ("", "0", "-5", "1e3", "abc", "10000000"):
        monkeypatch.setenv("HW_PERMIT_TESTS_MAX_RUNTIME", bad)
        assert _load(MODULE, "hw_permit_ceiling_bad").TESTS_MAX_RUNTIME_S == 3 * 3600


def test_bad_grace_value_is_read_before_the_shot(hw, monkeypatch):
    def broken():
        raise BrokenPipeError("stderr закрыт")
    monkeypatch.setattr(hw, "_kill_grace_s", broken)
    assert hw._Ceiling("tests", 1)._grace_s == hw.KILL_GRACE_DEFAULT_S


@needs_pidfd
def test_snapshot_kill_skips_pid_with_other_starttime(hw):
    victim = subprocess.Popen(["sleep", "300"])
    try:
        start = int(hw._read_stat_fields(victim.pid)[hw._STARTTIME_IDX])
        assert hw._ceiling_kill(victim.pid, start + 1) is False  # номер достался «другому»
        assert victim.poll() is None
        assert hw._ceiling_kill(victim.pid, start) is True
        assert victim.wait(timeout=5) == -9
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.wait()


def test_run_ceiling_with_closed_stderr_still_kills_tree(hw, monkeypatch, tmp_path):
    class Closed:
        """Канал закрыт к моменту истечения срока: падает только строка о сроке, прежние строки
        (например, о cgroup без делегирования) проходят — тест работает в обоих режимах."""
        def write(self, text):
            if "срок работы" in text:
                raise BrokenPipeError("раннер закрыл канал")
            return len(text)

        def flush(self):
            pass
    monkeypatch.setattr(hw, "TESTS_MAX_RUNTIME_S", 1)
    mark = tmp_path / "grand.pid"
    code = ("import subprocess,time;"
            "p=subprocess.Popen(['sleep','300']);"
            f"open({str(mark)!r},'w').write(str(p.pid));time.sleep(300)")
    monkeypatch.setattr(hw.sys, "stderr", Closed())
    rc, admission = hw.run_result("tests", [sys.executable, "-c", code])
    monkeypatch.undo()
    assert (rc, admission) == (124, False)
    assert _gone(hw, int(mark.read_text()))
