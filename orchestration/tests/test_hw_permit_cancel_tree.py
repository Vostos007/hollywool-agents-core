"""А1: отмена держателя гасит дерево процессов ребёнка до возврата слота.

Всё на подложном HW_PERMIT_DIR; процессы только свои (дети теста). Синхронизация
через файлы-маркеры и конечный deadline, без порогов «быстрее N с». Каждый вызов
run_result/acquire в тесте идёт под watchdog (поток с join(timeout) или подпроцесс).

Правило слота: он возвращается только после ПОДТВЕРЖДЁННОЙ пустоты группы; состояния
«пусто» / «занято» / «неизвестно» (последние два держат слот, ничего не сигналят).
"""

from __future__ import annotations

import importlib.util
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DEFAULT_MODULE = REPO / "orchestration" / "hw_permit.py"


def _module_path(env=None) -> Path:
    """Проверяемый модуль: всегда hw_permit.py текущего checkout.

    HW_PERMIT_TEST_MODULE (красная проверка на старой копии) действует только вне CI
    и только вместе с явным HW_PERMIT_TEST_ALT_OK=1; в CI — немедленный отказ."""
    env = os.environ if env is None else env
    alt = env.get("HW_PERMIT_TEST_MODULE")
    if not alt:
        return DEFAULT_MODULE
    if env.get("GITHUB_ACTIONS") == "true":
        pytest.fail("HW_PERMIT_TEST_MODULE задана в CI: подмена проверяемого модуля "
                    "запрещена, уберите переменную", pytrace=False)
    if env.get("HW_PERMIT_TEST_ALT_OK") != "1":
        return DEFAULT_MODULE
    return Path(alt)


MODULE = _module_path()
DEADLINE_S = 40.0

HOLDER_CODE = (
    "import importlib.util, json, sys\n"
    f"spec = importlib.util.spec_from_file_location('h', {str(MODULE)!r})\n"
    "m = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(m)\n"
    "rc, _ = m.run_result('tests', json.loads(sys.argv[1]))\n"
    "sys.exit(rc)\n"
)
# Сигнал держателю приходит после Popen, но ДО барьера (записи идентичности группы).
EARLY_SIGNAL_CODE = HOLDER_CODE.replace(
    "rc, _ =",
    "import os, signal\n"
    "real = m._write_group_identity\n"
    "def early(*a):\n"
    "    os.kill(os.getpid(), signal.SIGTERM)\n"
    "    return real(*a)\n"
    "m._write_group_identity = early\n"
    "rc, _ =",
)
# Раунд 12: сигнал приходит ВНУТРИ окна «проверка received -> запись g». Подмена os.write для
# «g» шлёт SIGTERM себе и фиксирует, успел ли выполниться обработчик до реальной записи.
WINDOW_SIGNAL_CODE = HOLDER_CODE.replace(
    "rc, _ =",
    "import os, signal, time\n"
    "box = []\n"
    "real_inst = m._install_handlers\n"
    "def inst(received):\n"
    "    box.append(received)\n"
    "    return real_inst(received)\n"
    "m._install_handlers = inst\n"
    "real_write = os.write\n"
    "def window_write(fd, data):\n"
    "    if data == b'g':\n"
    "        os.kill(os.getpid(), signal.SIGTERM)\n"
    "        time.sleep(0)\n"
    "        with open(os.environ['AT_WRITE'], 'w') as f:\n"
    "            f.write(str(len(box[0])))\n"
    "    return real_write(fd, data)\n"
    "os.write = window_write\n"
    "rc, _ =",
)


# Путь группы без cgroup гасит процессы только через pidfd (os.pidfd_open +
# signal.pidfd_send_signal). В Python без них (uv cpython на CI) эти тесты проверять нечего:
# отсутствие pidfd покрыто отдельными тестами `test_no_pidfd_*`.
needs_pidfd = pytest.mark.skipif(
    not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")),
    reason="нет os.pidfd_open / signal.pidfd_send_signal: тест проверяет путь через pidfd")


def _load():
    spec = importlib.util.spec_from_file_location("hw_permit_cancel_tree", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def hw(tmp_path, monkeypatch):
    root = tmp_path / "cgroup"
    leaf = root / "synthetic.scope"
    leaf.mkdir(parents=True)
    for name, value in (("high", "max"), ("max", "max"), ("current", "0")):
        (leaf / f"memory.{name}").write_text(value)
    proc = tmp_path / "membership"
    proc.write_text("0::/synthetic.scope\n")
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("HW_PERMIT_CGROUP_ROOT", str(root))
    monkeypatch.setenv("HW_PERMIT_PROC_CGROUP", str(proc))
    monkeypatch.delenv("HW_PERMIT_HELD", raising=False)
    monkeypatch.setenv("HW_PERMIT_SLOTS_TESTS", "1")
    monkeypatch.setenv("HW_PERMIT_MIN_MEM_MB", "1")
    monkeypatch.setenv("HW_PERMIT_MAX_LOAD_PER_CORE", "10000")
    monkeypatch.setenv("HW_PERMIT_KILL_GRACE_S", "1")
    return _load()


@pytest.fixture()
def cleanup(hw):
    """Добивает группы и процессы, которые тест породил сам."""
    procs: list[subprocess.Popen] = []
    pgids: list[int] = []
    yield procs, pgids
    for pgid in pgids:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
    for p in procs:
        if p.poll() is None:
            p.kill()
        p.wait(timeout=DEADLINE_S)


def _bounded(fn, *args, limit: float = DEADLINE_S, **kwargs):
    """Вызов под watchdog: зависание — понятный assert, а не вечный тест."""
    box: dict = {}

    def target():
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 — пробросим в поток теста
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(limit)
    assert not thread.is_alive(), f"зависло: {getattr(fn, '__name__', fn)}"
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _until(predicate, what: str, limit: float = DEADLINE_S):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"не дождались: {what}")


def _read_int(path: Path):
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _dead(pid: int) -> bool:
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return text.rsplit(")", 1)[1].split()[0] == "Z"


def _start_holder(hw, tmp_path, cleanup, script: str, env_extra=None, code=HOLDER_CODE,
                  cmd=None):
    procs, pgids = cleanup
    marks = tmp_path / "marks"
    marks.mkdir(exist_ok=True)
    env = os.environ.copy()
    env["MARKS"] = str(marks)
    env.update(env_extra or {})
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", code, json.dumps(cmd or ["sh", "-c", script])],
        env=env, stderr=subprocess.DEVNULL,
    )
    procs.append(holder)
    child = _until(lambda: _read_int(marks / "child"), "pid ребёнка")
    grand = _until(lambda: _read_int(marks / "grand"), "pid внука")
    holder_json = Path(os.environ["HW_PERMIT_DIR"]) / "tests-0.json"
    def identity():
        rec = json.loads(holder_json.read_text()) if holder_json.exists() else {}
        # без cgroup — pgid группы; с cgroup группа == сессия ребёнка (start_new_session)
        return rec.get("pgid") or (child if rec.get("cg_leaf") else None)

    pgid = _until(identity, "идентичность в записи держателя")
    pgids.append(pgid)
    return holder, child, grand, pgid


GRAND = 'sleep 300 & echo $! > "$MARKS/grand.tmp"; mv "$MARKS/grand.tmp" "$MARKS/grand"; '
CHILD = 'echo $$ > "$MARKS/child.tmp"; mv "$MARKS/child.tmp" "$MARKS/child"; '


def _slot_is_free(hw) -> bool:
    def probe() -> bool:
        fd, index = hw._free_slots("tests")
        if fd is None:
            return False
        hw.release("tests", index, fd)
        return True

    return _bounded(probe)


@needs_pidfd
def test_sigterm_to_holder_kills_whole_tree_before_slot_returns(hw, tmp_path, cleanup):
    holder, child, grand, pgid = _start_holder(
        hw, tmp_path, cleanup, CHILD + GRAND + "wait")
    assert pgid == child  # свой сеанс: pgid == pid ребёнка
    holder.send_signal(signal.SIGTERM)
    assert holder.wait(timeout=DEADLINE_S) == 128 + signal.SIGTERM
    assert hw._group_members(pgid) == []
    assert _dead(grand) and _dead(child)
    assert _slot_is_free(hw)


@needs_pidfd
def test_child_ignoring_sigterm_is_killed_after_grace(hw, tmp_path, cleanup):
    holder, child, grand, pgid = _start_holder(
        hw, tmp_path, cleanup, "trap '' TERM; " + CHILD + GRAND + "sleep 300")
    holder.send_signal(signal.SIGTERM)
    assert holder.wait(timeout=DEADLINE_S) == 128 + signal.SIGTERM
    assert hw._group_members(pgid) == []
    assert _dead(child)
    assert _slot_is_free(hw)


@needs_pidfd
def test_holder_sigkill_orphan_group_keeps_slot_busy_until_reaped(
        hw, tmp_path, cleanup, monkeypatch):
    holder, child, grand, pgid = _start_holder(
        hw, tmp_path, cleanup, CHILD + GRAND + "wait")
    holder.kill()
    holder.wait(timeout=DEADLINE_S)
    _until(lambda: _dead(child), "смерть прямого ребёнка (PDEATHSIG)")
    assert not _dead(grand)  # внук-сирота жив
    assert hw._read_holder("tests", 0)["orphan"] is True
    assert hw.free_slots("tests") == 0
    # Группу погасить не удаётся → слот не выдаётся, внук не тронут чужими руками.
    real = hw._signal_group
    monkeypatch.setattr(hw, "_signal_group", lambda *a: None)
    monkeypatch.setattr(hw, "GROUP_EMPTY_WAIT_S", 0.3)
    with pytest.raises(hw.PermitTimeout):
        _bounded(hw.acquire, "tests", ["x"], sleep=lambda s: time.sleep(0.05), timeout_s=0.5)
    assert not _dead(grand)
    # Гасится по правилам → слот выдан, группа пуста.
    monkeypatch.setattr(hw, "_signal_group", real)
    fd, index = _bounded(hw.acquire, "tests", ["x"], sleep=lambda s: time.sleep(0.05),
                         timeout_s=DEADLINE_S)
    try:
        assert hw._group_members(pgid) == []
        assert _dead(grand)
        assert "pgid" not in json.loads(
            (Path(os.environ["HW_PERMIT_DIR"]) / "tests-0.json").read_text())
    finally:
        hw.release("tests", index, fd)


def test_pdeathsig_kills_direct_child_when_holder_is_sigkilled(hw, tmp_path, cleanup):
    holder, child, grand, pgid = _start_holder(
        hw, tmp_path, cleanup, CHILD + GRAND + "wait")
    assert not _dead(child)
    holder.kill()
    holder.wait(timeout=DEADLINE_S)
    _until(lambda: _dead(child), "смерть прямого ребёнка (PDEATHSIG)")


def test_stats_filled_and_optional(hw):
    stats: dict = {}
    assert _bounded(hw.run_result, "tests", [sys.executable, "-c", "pass"],
                    stats=stats) == (0, False)
    assert set(stats) == {"wait_s", "run_s"}
    assert all(isinstance(v, float) and v >= 0 for v in stats.values())
    assert _bounded(hw.run_result, "tests",
                    [sys.executable, "-c", "raise SystemExit(7)"]) == (7, False)
    assert _bounded(hw.cmd_run, "tests", [sys.executable, "-c", "pass"]) == 0
    assert _slot_is_free(hw)


@needs_pidfd
def test_normal_exit_reaps_straggler_grandchild_before_release(hw, tmp_path):
    marker = tmp_path / "straggler"
    script = f'sleep 300 & echo $! > {marker}; exit 0'
    assert _bounded(hw.run_result, "tests", ["sh", "-c", script]) == (0, False)
    pid = int(marker.read_text())
    assert _dead(pid)
    assert _slot_is_free(hw)




# --- Идентичность группы и три состояния (находки Codex, раунд 2) --------------


def _slots_dir() -> Path:
    path = Path(os.environ["HW_PERMIT_DIR"])
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_record(hw, **fields):
    """Запись мёртвого держателя с группой; pid уже завершённого процесса."""
    dead = subprocess.Popen(["true"])
    dead.wait(timeout=DEADLINE_S)
    rec = {"pid": dead.pid, "cwd": "/", "cmd": "x", "kind": "tests", "slot": 0}
    rec.update(fields)
    (_slots_dir() / "tests-0.json").write_text(json.dumps(rec))
    return rec


def _identity(hw, pgid, **override):
    ident = hw._group_identity(pgid)
    ident.update(override)
    return ident


def _spawn_group(cleanup):
    procs, pgids = cleanup
    victim = subprocess.Popen(["sleep", "300"], start_new_session=True)
    procs.append(victim)
    pgids.append(victim.pid)
    _until(lambda: hw_stat_ready(victim.pid), "старт sleep")
    return victim


def hw_stat_ready(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_reused_pgid_of_foreign_group_is_empty_and_never_signalled(hw, cleanup):
    """Находка 1: pgid записи теперь чужая группа (starttime лидера другой)."""
    victim = _spawn_group(cleanup)
    real = hw._group_identity(victim.pid)
    _write_record(hw, **{**real, "leader_starttime": real["leader_starttime"] - 1000})
    assert hw._group_state(json.loads((_slots_dir() / "tests-0.json").read_text())).status == "empty"
    assert _bounded(hw._reap_orphan, "tests", 0) is True
    assert victim.poll() is None and not _dead(victim.pid)  # ни одного сигнала
    assert not (_slots_dir() / "tests-0.json").exists()
    fd, index = _bounded(hw.acquire, "tests", ["x"], timeout_s=DEADLINE_S)
    hw.release("tests", index, fd)


def test_other_boot_id_means_group_is_gone(hw, cleanup):
    victim = _spawn_group(cleanup)
    rec = _write_record(hw, **_identity(hw, victim.pid, boot_id="другая-загрузка"))
    assert hw._group_state(rec).status == "empty"
    assert _bounded(hw._reap_orphan, "tests", 0) is True
    assert victim.poll() is None


@needs_pidfd
def test_leader_gone_members_are_signalled_by_pid_only_if_started_after_leader(hw, tmp_path, cleanup):
    """Лидер ушёл, внук жив: сигналим по pid только процессам не старше лидера."""
    procs, pgids = cleanup
    marker = tmp_path / "grand"
    leader = subprocess.Popen(
        ["sh", "-c", f"sleep 300 & echo $! > {marker}; exit 0"], start_new_session=True)
    procs.append(leader)
    pgids.append(leader.pid)
    leader.wait(timeout=DEADLINE_S)
    grand = _until(lambda: _read_int(marker), "pid внука")
    start = hw._read_stat_fields(grand)[hw._STARTTIME_IDX]
    older = {"pgid": leader.pid, "boot_id": hw._boot_id(), "uid": os.getuid(),
             "leader_starttime": int(start) + 10_000}  # «лидер» младше внука
    assert hw._group_state(older).status == "empty"
    ours = {**older, "leader_starttime": int(start) - 1}
    state = hw._group_state(ours)
    assert (state.status, state.leader, state.pids) == ("busy", False, (grand,))
    assert _bounded(hw._terminate_group, ours).status == "empty"
    assert _dead(grand)


@needs_pidfd
def test_unknown_state_keeps_slot_busy_shows_reason_and_recovers(hw, cleanup, monkeypatch, capsys):
    """Находка 4: ошибка чтения /proc = «неизвестно» (занято, без сигналов), потом отпускает."""
    victim = _spawn_group(cleanup)
    _write_record(hw, **_identity(hw, victim.pid))
    real_scan = hw._scan_group
    monkeypatch.setattr(hw, "_scan_group", lambda pgid: None)
    assert hw._group_members(victim.pid) is None
    assert hw._read_holder("tests", 0)["group_status"] == "unknown"
    assert hw.free_slots("tests") == 0
    assert not _slot_is_free(hw)
    with pytest.raises(hw.PermitTimeout):
        _bounded(hw.acquire, "tests", ["x"], sleep=lambda s: time.sleep(0.05), timeout_s=0.5)
    hw.cmd_status()
    assert "неизвестно: ошибка чтения /proc" in capsys.readouterr().out
    assert victim.poll() is None  # под неизвестностью никого не трогали
    # Состояние стало «занято» → гасим по правилам; затем слот выдаётся.
    monkeypatch.setattr(hw, "_scan_group", real_scan)
    fd, index = _bounded(hw.acquire, "tests", ["x"], sleep=lambda s: time.sleep(0.05),
                         timeout_s=DEADLINE_S)
    hw.release("tests", index, fd)
    assert _dead(victim.pid)


def test_foreign_uid_and_unsafe_pgids_are_unknown_and_never_signalled(hw, cleanup, monkeypatch):
    victim = _spawn_group(cleanup)
    ident = _identity(hw, victim.pid)
    real_uid = hw._uid_of_pid
    # Чужой uid процесса при совпавшем starttime: подменяем функцию проверки uid.
    monkeypatch.setattr(hw, "_uid_of_pid", lambda pid: os.getuid() + 1)
    rec = _write_record(hw, **ident)
    assert hw._group_state(rec).status == "unknown"
    assert _bounded(hw._terminate_group, rec).status == "unknown"
    assert _bounded(hw._reap_orphan, "tests", 0) is False  # слот занят
    assert victim.poll() is None and (_slots_dir() / "tests-0.json").exists()
    monkeypatch.setattr(hw, "_uid_of_pid", real_uid)
    # Запись про чужой uid и ошибка проверки uid.
    assert hw._group_state({**ident, "uid": os.getuid() + 1}).status == "unknown"
    monkeypatch.setattr(hw, "_uid_of_pid", lambda pid: (_ for _ in ()).throw(PermissionError()))
    assert hw._group_state(ident).status == "unknown"
    monkeypatch.setattr(hw, "_uid_of_pid", real_uid)
    # Небезопасные pgid: <= 1, свой, не число, нет идентичности.
    for bad in (0, 1, os.getpgrp(), "7", None):
        rec = _write_record(hw, **{**ident, "pgid": bad})
        assert hw._group_state(rec).status == "unknown"
        assert _bounded(hw._reap_orphan, "tests", 0) is False
    rec = _write_record(hw, pgid=victim.pid)  # pgid без идентичности
    assert hw._group_state(rec).status == "unknown"
    assert victim.poll() is None and not _dead(victim.pid)


@needs_pidfd
def test_failed_cleanup_leaves_record_and_next_acquire_does_not_get_slot(
        hw, tmp_path, cleanup, monkeypatch):
    """Находка 2 + 6: группа не пустеет → слот не возвращается, запись cleanup_pending."""
    marker = tmp_path / "straggler"
    real_signal = hw._signal_group
    monkeypatch.setattr(hw, "_signal_group", lambda *a: None)  # SIGTERM/SIGKILL «не доходят»
    monkeypatch.setattr(hw, "GROUP_EMPTY_WAIT_S", 0.3)
    monkeypatch.setenv("HW_PERMIT_KILL_GRACE_S", "0.2")
    script = f"sleep 300 & echo $! > {marker}; exit 0"
    assert _bounded(hw.run_result, "tests", ["sh", "-c", script]) == (0, False)
    straggler = int(marker.read_text())
    cleanup[1].append(_read_pgid_of(straggler))
    rec = json.loads((_slots_dir() / "tests-0.json").read_text())
    assert rec["cleanup_pending"] is True and rec["pgid"] == _read_pgid_of(straggler)
    assert not _dead(straggler)
    # Замок отпущен, но слот занят: ни acquire, ни счётчик его не отдают.
    assert hw.free_slots("tests") == 0
    with pytest.raises(hw.PermitTimeout):
        _bounded(hw.acquire, "tests", ["x"], sleep=lambda s: time.sleep(0.05), timeout_s=0.5)
    assert hw._read_holder("tests", 0)["orphan"] is True
    # Сигналы снова доходят → следующая попытка дочищает и выдаёт слот.
    monkeypatch.setattr(hw, "_signal_group", real_signal)
    monkeypatch.setattr(hw, "GROUP_EMPTY_WAIT_S", 10.0)
    monkeypatch.setenv("HW_PERMIT_KILL_GRACE_S", "1")
    fd, index = _bounded(hw.acquire, "tests", ["x"], sleep=lambda s: time.sleep(0.05),
                         timeout_s=DEADLINE_S)
    hw.release("tests", index, fd)
    assert _dead(straggler)


def _read_pgid_of(pid: int) -> int:
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[2])


def test_sigterm_before_barrier_leaves_no_survivors_and_returns_slot(hw, tmp_path, cleanup):
    """Находка 3: сигнал после Popen, до записи идентичности и барьера. Исход не зависит от
    планирования: маркеры команды НЕ ждём (она могла стартовать или нет); после выхода
    держателя все записавшие маркеры процессы мертвы, слот свободен."""
    procs, _pgids = cleanup
    marks = tmp_path / "marks"
    marks.mkdir()
    env = os.environ.copy()
    env["MARKS"] = str(marks)
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", EARLY_SIGNAL_CODE,
         json.dumps(["sh", "-c", CHILD + GRAND + "wait"])],
        env=env, stderr=subprocess.DEVNULL,
    )
    procs.append(holder)
    assert holder.wait(timeout=DEADLINE_S) == 128 + signal.SIGTERM
    for name in ("child", "grand"):  # пустота доказана до выхода: позже маркеры не появятся
        pid = _read_int(marks / name)
        assert pid is None or _dead(pid)
    assert not (Path(os.environ["HW_PERMIT_DIR"]) / "tests-0.json").exists()
    assert _slot_is_free(hw)


def test_sigterm_accepted_before_barrier_never_starts_command(hw, tmp_path, cleanup):
    """Раунд 11: отмена принята до отправки «g» -> команда НЕ стартует (маркер, который она
    пишет первым действием, не создан), лист удалён, слот свободен, rc 128+SIGTERM.
    Сигнал шлёт подмена записи идентичности (до точки отправки «g»), не тайминг."""
    procs, _pgids = cleanup
    marker = tmp_path / "ran-first"
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", EARLY_SIGNAL_CODE,
         json.dumps(["sh", "-c", f"echo x > {marker}; sleep 300"])],
        stderr=subprocess.DEVNULL,
    )
    procs.append(holder)
    assert holder.wait(timeout=DEADLINE_S) == 128 + signal.SIGTERM
    assert not marker.exists()
    assert not (Path(os.environ["HW_PERMIT_DIR"]) / "tests-0.json").exists()
    assert _slot_is_free(hw)


@needs_pidfd
def test_signal_inside_check_write_window_is_ordered_after_start_decision(hw, tmp_path, cleanup):
    """Раунд 12: SIGTERM внутри окна «проверка received + запись g» не выполняет обработчик до
    записи (маска сигналов): решение «старт» принято раньше отмены; отмена идёт обычной очисткой."""
    procs, _pgids = cleanup
    at_write = tmp_path / "received-at-write"
    env = os.environ.copy()
    env["AT_WRITE"] = str(at_write)
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", WINDOW_SIGNAL_CODE, json.dumps(["sh", "-c", "sleep 300"])],
        env=env, stderr=subprocess.DEVNULL,
    )
    procs.append(holder)
    assert holder.wait(timeout=DEADLINE_S) == 128 + signal.SIGTERM
    assert at_write.read_text() == "0"  # обработчик не вмешался в окно
    assert not (Path(os.environ["HW_PERMIT_DIR"]) / "tests-0.json").exists()
    assert _slot_is_free(hw)


def test_sigterm_accepted_before_barrier_removes_leaf_in_real_cgroup(cg, tmp_path, cleanup):
    """То же в настоящей cgroup: лист создан, помощник вошёл, «g» не отправлен -> лист удалён."""
    procs, _pgids = cleanup
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    marker = tmp_path / "ran-first"
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", EARLY_SIGNAL_CODE,
         json.dumps(["sh", "-c", f"echo x > {marker}; sleep 300"])],
        stderr=subprocess.DEVNULL,
    )
    procs.append(holder)
    assert holder.wait(timeout=DEADLINE_S) == 128 + signal.SIGTERM
    assert not marker.exists()
    assert _leaves(root) == []
    assert _slot_is_free(cg)


def test_identity_write_failure_kills_child_and_returns_slot(hw, tmp_path, monkeypatch, capsys):
    """Находка 3: ошибка записи идентичности не молчит, команда не запускается."""
    marker = tmp_path / "ran"

    def broken(*a):
        raise OSError("диск полон")

    monkeypatch.setattr(hw, "_write_group_identity", broken)
    rc, timeout = _bounded(hw.run_result, "tests", ["sh", "-c", f"echo x > {marker}"])
    assert rc != 0 and timeout is False
    assert "идентичность группы" in capsys.readouterr().err
    assert not marker.exists()
    assert _slot_is_free(hw)


def test_missing_command_does_not_hang_and_returns_slot(hw):
    rc, _ = _bounded(hw.run_result, "tests", ["/нет/такой/команды"])
    assert rc == 127
    assert _slot_is_free(hw)


def test_run_result_from_non_main_thread_works_without_handlers(hw):
    seen = {}

    def work():
        seen["main"] = threading.current_thread() is threading.main_thread()
        return hw.run_result("tests", [sys.executable, "-c", "raise SystemExit(5)"])

    assert _bounded(work) == (5, False)
    assert seen["main"] is False
    assert _slot_is_free(hw)


def test_held_slot_without_child_group_behaves_as_before(hw):
    """permit() из чужого процесса: запись без pgid, группы нет, выход освобождает."""
    def hold() -> None:
        with hw.permit("tests") as index:
            record = json.loads((_slots_dir() / f"tests-{index}.json").read_text())
            assert "pgid" not in record

    _bounded(hold)
    assert _slot_is_free(hw)


# --- Раунд 3: pidfd, вложенные запуски, грейс, выбор модуля --------------------


@needs_pidfd
def test_signals_go_only_through_pidfd_never_killpg_or_kill_by_number(hw, cleanup, monkeypatch):
    victim = _spawn_group(cleanup)
    rec = _write_record(hw, **_identity(hw, victim.pid))

    def forbidden(*_a, **_k):
        raise AssertionError("сигнал по числу: killpg/os.kill запрещены")

    with monkeypatch.context() as m:
        m.setattr(hw.os, "killpg", forbidden)
        m.setattr(hw.os, "kill", forbidden)
        assert _bounded(hw._terminate_group, rec).status == "empty"
    assert _dead(victim.pid)


@needs_pidfd
def test_pid_swapped_to_new_process_after_check_gets_no_signal(hw, cleanup, monkeypatch):
    """Находка 1: после проверки номер перешёл к новому процессу (starttime 200 вместо 100)."""
    victim = _spawn_group(cleanup)
    rec = _write_record(hw, **_identity(hw, victim.pid))
    assert hw._group_state(rec).status == "busy"  # проверка прошла: «старый» процесс
    real_stat = hw._read_stat_fields
    swapped = {"on": True}

    def stat_of_new_owner(pid):
        fields = real_stat(pid)
        if swapped["on"] and pid == victim.pid and fields is not None:
            fields = list(fields)
            fields[hw._STARTTIME_IDX] = str(int(fields[hw._STARTTIME_IDX]) + 100)
        return fields

    sent: list[int] = []
    real_send = hw.signal.pidfd_send_signal

    def spy(fd, sig, *a, **k):
        if sig != 0:
            sent.append(sig)
        return real_send(fd, sig, *a, **k)

    monkeypatch.setattr(hw, "_read_stat_fields", stat_of_new_owner)
    monkeypatch.setattr(hw.signal, "pidfd_send_signal", spy)
    hw._signal_group(rec, signal.SIGKILL)
    assert sent == [] and not _dead(victim.pid)
    # Контроль: без подмены тот же вызов сигналит (тест различает оба исхода).
    swapped["on"] = False
    hw._signal_group(rec, signal.SIGKILL)
    assert sent == [signal.SIGKILL]
    _until(lambda: _dead(victim.pid), "смерть процесса после SIGKILL")


@needs_pidfd
def test_process_of_other_group_with_same_uid_is_never_touched(hw, cleanup):
    ours = _spawn_group(cleanup)
    other = _spawn_group(cleanup)
    rec = _write_record(hw, **_identity(hw, ours.pid))
    assert _bounded(hw._terminate_group, rec).status == "empty"
    assert _dead(ours.pid)
    assert other.poll() is None and not _dead(other.pid)


@needs_pidfd
def test_nested_run_stays_in_outer_group_and_orphans_are_reaped_with_it(
        hw, tmp_path, cleanup):
    """Находка 2: вложенный run_result без новой сессии; внешняя очистка берёт всех."""
    inner = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('h', sys.argv[1])\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "rc, _ = m.run_result('tests', ['sh', '-c', sys.argv[2]])\n"
        "sys.exit(rc)\n"
    )
    script = CHILD + GRAND + "wait"
    holder, child, grand, pgid = _start_holder(
        hw, tmp_path, cleanup, script,
        cmd=[sys.executable, "-I", "-c", inner, str(MODULE), script])
    assert pgid != child  # pgid — внешний ребёнок (python), вложенный sh в той же группе
    assert _read_pgid_of(child) == pgid and _read_pgid_of(grand) == pgid
    assert json.loads((_slots_dir() / "tests-0.json").read_text())["pgid"] == pgid
    holder.kill()
    holder.wait(timeout=DEADLINE_S)
    _until(lambda: _dead(pgid), "смерть внешнего ребёнка (PDEATHSIG)")
    assert not _dead(child) and not _dead(grand)  # вложенные процессы пережили
    assert hw._read_holder("tests", 0)["orphan"] is True
    assert hw.free_slots("tests") == 0
    fd, index = _bounded(hw.acquire, "tests", ["x"], sleep=lambda s: time.sleep(0.05),
                         timeout_s=DEADLINE_S)
    try:
        assert hw._group_members(pgid) == []
        assert _dead(child) and _dead(grand)
    finally:
        hw.release("tests", index, fd)


@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "-1", "1e9", "301", "abc", ""])
def test_bad_kill_grace_falls_back_to_default_with_one_warning(hw, monkeypatch, capsys, raw):
    monkeypatch.setenv("HW_PERMIT_KILL_GRACE_S", raw)
    assert hw._kill_grace_s() == 20.0
    assert hw._kill_grace_s() == 20.0
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "HW_PERMIT_KILL_GRACE_S" in err[0]


@pytest.mark.parametrize("raw,expected", [("0", 0.0), ("2.5", 2.5), ("300", 300.0)])
def test_good_kill_grace_is_taken_silently(hw, monkeypatch, capsys, raw, expected):
    monkeypatch.setenv("HW_PERMIT_KILL_GRACE_S", raw)
    assert hw._kill_grace_s() == expected
    monkeypatch.delenv("HW_PERMIT_KILL_GRACE_S")
    assert hw._kill_grace_s() == 20.0
    assert capsys.readouterr().err == ""


def test_test_module_override_is_ignored_unless_explicit_and_refused_in_ci(tmp_path):
    alt = str(tmp_path / "old.py")
    assert _module_path({}) == DEFAULT_MODULE
    assert _module_path({"HW_PERMIT_TEST_MODULE": alt}) == DEFAULT_MODULE  # без ALT_OK
    assert _module_path({"HW_PERMIT_TEST_MODULE": alt,
                         "HW_PERMIT_TEST_ALT_OK": "0"}) == DEFAULT_MODULE
    assert _module_path({"HW_PERMIT_TEST_MODULE": alt,
                         "HW_PERMIT_TEST_ALT_OK": "1"}) == Path(alt)
    for ok in ("1", "0", None):
        env = {"HW_PERMIT_TEST_MODULE": alt, "GITHUB_ACTIONS": "true"}
        if ok:
            env["HW_PERMIT_TEST_ALT_OK"] = ok
        with pytest.raises(pytest.fail.Exception, match="CI"):
            _module_path(env)
    assert _module_path({"GITHUB_ACTIONS": "true"}) == DEFAULT_MODULE  # без переменной — норма


# --- Раунд 6: cgroup вместо слежки по /proc ----------------------------------------
#
# Реальные тесты идут в листах hw-permit-test-* под делегированным корнем (на этом хосте
# orca-worker.service); без делегирования — skip, а при HW_PERMIT_REQUIRE_CGROUP=1 — fail.
# Свой процесс и подгруппу `main` тест не трогает.


def _real_root():
    """Делегированный корень по настоящему /proc/self/cgroup; None — нет."""
    spec = importlib.util.spec_from_file_location("hw_permit_probe", MODULE)
    probe = importlib.util.module_from_spec(spec)
    saved = {k: os.environ.get(k) for k in ("HW_PERMIT_PROC_CGROUP", "HW_PERMIT_CGROUP_ROOT")}
    try:
        os.environ["HW_PERMIT_PROC_CGROUP"] = "/proc/self/cgroup"
        os.environ["HW_PERMIT_CGROUP_ROOT"] = "/sys/fs/cgroup"
        spec.loader.exec_module(probe)
        return probe._delegated_root()
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# Уникальный префикс сессии: листы одной сессии не пересекаются с чужими тестовыми.
SESSION = f"hw-permit-test-{uuid.uuid4().hex[:8]}"
_REGISTRY: dict[str, int] = {}  # путь листа -> inode на момент регистрации


def _register(path) -> None:
    try:
        _REGISTRY[str(path)] = os.stat(path).st_ino
    except OSError:
        pass


# Запас по числу задач (pids) у хозяина: службы раннера CI живут под TasksMax, лимит общий с
# Runner.Listener; тест, исчерпавший его, убивает раннера (03.11: Listener не создал поток).
PIDS_MIN_HEADROOM = 1000
CGROUP_TOP = Path("/sys/fs/cgroup")


def _pids_headroom(start: Path, top: Path = CGROUP_TOP) -> int | None:
    """Наименьший запас min(pids.max - pids.current) от start вверх до top включительно;
    None — ни один лимит не читается или лимитов нет (`max`)."""
    best = None
    node = Path(start)
    while True:
        try:
            raw = (node / "pids.max").read_text().strip()
            cur = int((node / "pids.current").read_text().strip())
            if raw != "max":
                room = int(raw) - cur
                best = room if best is None else min(best, room)
        except (OSError, ValueError):
            pass
        if node == top or node == node.parent:
            return best
        node = node.parent


def _skip_if_pids_tight(root: Path, top: Path = CGROUP_TOP,
                        need: int = PIDS_MIN_HEADROOM) -> None:
    room = _pids_headroom(root, top)
    if room is not None and room < need:
        pytest.skip(f"у хозяина мало задач: запас pids {room} < {need}; "
                    "тест с форк-штормом мог бы убить службу раннера")


@pytest.fixture()
def cg(hw, monkeypatch):
    """Модуль с настоящей cgroup; teardown убивает и удаляет только свои листы."""
    root = _real_root()
    if root is None:
        if os.environ.get("HW_PERMIT_REQUIRE_CGROUP") == "1":
            pytest.fail("cgroup не делегирован, а HW_PERMIT_REQUIRE_CGROUP=1")
        pytest.skip("cgroup не делегирован")
    _skip_if_pids_tight(root)
    monkeypatch.setenv("HW_PERMIT_PROC_CGROUP", "/proc/self/cgroup")
    monkeypatch.setenv("HW_PERMIT_CGROUP_ROOT", "/sys/fs/cgroup")
    monkeypatch.setenv("HW_PERMIT_MAX_CPU_PSI", "100000")
    monkeypatch.setenv("HW_PERMIT_LEAF_PREFIX", SESSION)
    mod = _load()
    mod.CGROUP_ROOT = Path("/sys/fs/cgroup")
    real_make = mod._make_leaf

    def registering(kind, index):
        leaf = real_make(kind, index)
        if leaf is not None:
            _register(leaf)
        return leaf

    mod._make_leaf = registering
    yield mod
    # teardown: только зарегистрированные листы с совпавшим inode (чужие не трогаем)
    _leaves(root)  # увиденное под уникальным префиксом сессии тоже регистрируется
    for path, ino in sorted(_REGISTRY.items(), key=lambda kv: -len(kv[0])):
        leaf = Path(path)
        try:
            if os.stat(leaf).st_ino != ino:
                continue
        except OSError:
            continue
        try:
            (leaf / "cgroup.kill").write_text("1")
        except OSError:
            pass
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and mod._leaf_populated(leaf):
            time.sleep(0.05)
        try:
            mod._remove_dirs(leaf)
        except OSError:
            pass
    _REGISTRY.clear()


def _leaves(root: Path):
    """Листы этой сессии в корне; увиденные регистрируются для teardown."""
    found = sorted(root.glob(f"{SESSION}-*"))
    for leaf in found:
        if str(leaf) not in _REGISTRY:
            _register(leaf)
    return found


def _holder_record():
    return json.loads((_slots_dir() / "tests-0.json").read_text())


def _wait_record_leaf():
    """Запись держателя с листом (появляется до старта команды)."""
    return _until(lambda: (lambda r: r if r.get("cg_leaf") else None)(
        _holder_record() if (_slots_dir() / "tests-0.json").exists() else {}), "лист в записи")


# внук уходит в свою сессию, глушит TERM и форкает в цикле (с потолком, чтобы тест не мог
# завалить хост, если гашение сломано: общий лимит задач службы раннера не исчерпывается)
FORKER_MAX = 200
FORKER = (f"setsid sh -c 'trap \"\" TERM; i=0; while [ $i -lt {FORKER_MAX} ]; do sleep 300 & "
          "i=$((i+1)); sleep 0.01; done; sleep 300' & ")
FORK_LOOP_MAX = 300  # потолок итераций бесконечного на вид цикла форка


def test_leaf_kills_setsid_forking_grandchild_ignoring_term(cg, tmp_path, cleanup):
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    holder, child, grand, pgid = _start_holder(
        cg, tmp_path, cleanup,
        CHILD + GRAND + FORKER + "wait")
    rec = _holder_record()
    leaf = Path(rec["cg_leaf"])
    assert rec["proof"] == "cgroup" and leaf.parent == root
    assert leaf.name.startswith(f"{SESSION}-tests-0-")
    assert os.stat(leaf).st_ino == rec["cg_ino"]
    holder.send_signal(signal.SIGTERM)
    assert holder.wait(timeout=DEADLINE_S) == 128 + signal.SIGTERM
    assert not leaf.exists()  # populated 0, затем rmdir
    assert _dead(grand) and _dead(child)
    assert _slot_is_free(cg)
    assert _leaves(root) == []


def test_fork_during_kill_does_not_escape(cg, tmp_path):
    """Цикл форков живёт до конца: cgroup.kill убивает и тех, кто родился во время kill."""
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    marker = tmp_path / "forks"
    # оболочка выходит только после подтверждённого первого форка (маркер с PID), с потолком
    script = (f"trap '' TERM; ( j=0; while [ $j -lt {FORK_LOOP_MAX} ]; do sleep 300 & "
              f"echo $! >> {marker}; j=$((j+1)); sleep 0.01; done ) & "
              f"i=0; while [ ! -s {marker} ] && [ $i -lt 4000 ]; do sleep 0.01; i=$((i+1)); done; "
              f"[ -s {marker} ] || exit 3; exit 0")
    assert _bounded(cg.run_result, "tests", ["sh", "-c", script], limit=DEADLINE_S) == (0, False)
    assert _leaves(root) == []
    pids = [int(x) for x in marker.read_text().split()]
    assert pids and all(_dead(p) for p in pids)
    assert _slot_is_free(cg)


def test_unreaped_zombie_does_not_keep_leaf_populated(cg):
    """Факт ядра (6.12): неподобранный зомби не в cgroup.procs и не держит `populated`;
    rmdir листа с зомби проходит. Родитель зомби живёт в другом нашем листе."""
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    a, b = cg._make_leaf("tests", 0), cg._make_leaf("tests", 1)
    code = ("import os, sys, time\n"
            f"open({str(a / 'cgroup.procs')!r}, 'w').write(str(os.getpid()))\n"
            "pid = os.fork()\n"
            "if pid == 0:\n"
            "    os._exit(0)\n"
            "print(pid, flush=True)\n"
            "time.sleep(300)\n")
    parent = subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE)
    try:
        fd = parent.stdout.fileno()
        deadline = time.monotonic() + DEADLINE_S
        line = b""
        while not line.endswith(b"\n"):  # порциями до \n, единый deadline
            left = deadline - time.monotonic()
            assert left > 0, "родитель не сообщил PID зомби в срок"
            ready, _w, _x = select.select([fd], [], [], left)
            if ready:
                chunk = os.read(fd, 64)
                assert chunk, "родитель закрыл вывод, не сообщив PID зомби"
                line += chunk
        zombie = int(line)
        _until(lambda: not hw_stat_ready(zombie), "внук стал зомби")
        assert cg._leaf_populated(a) is True  # пока родитель в листе
        (b / "cgroup.procs").write_text(str(parent.pid))  # родитель ушёл в b
        assert cg._leaf_populated(a) is False  # в a остался только зомби
        assert cg._leaf_check({"cg_leaf": str(a), "cg_ino": os.stat(a).st_ino,
                               "boot_id": cg._boot_id()}, "tests", 0)[0] == "drained"
        assert cg._terminate_leaf({"cg_leaf": str(a), "cg_ino": os.stat(a).st_ino,
                                   "boot_id": cg._boot_id()}, "tests", 0).status == "empty"
        assert not a.exists()  # зомби жив, лист удалён
    finally:
        parent.kill()
        parent.wait(timeout=DEADLINE_S)
        for slot, leaf in enumerate((a, b)):
            if leaf.exists():
                cg._terminate_leaf({"cg_leaf": str(leaf), "cg_ino": os.stat(leaf).st_ino,
                                    "boot_id": cg._boot_id()}, "tests", slot)
    assert _leaves(root) == []


def test_sigkilled_holder_mid_run_next_acquire_cleans_leaf(cg, tmp_path, cleanup):
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    holder, child, grand, pgid = _start_holder(
        cg, tmp_path, cleanup, CHILD + GRAND + FORKER + "wait")
    leaf = Path(_holder_record()["cg_leaf"])
    holder.kill()
    holder.wait(timeout=DEADLINE_S)
    _until(lambda: _dead(child), "смерть прямого ребёнка (PDEATHSIG)")
    assert not _dead(grand) and leaf.exists()  # внуки в листе живы
    assert cg._read_holder("tests", 0)["orphan"] is True
    assert cg.free_slots("tests") == 0
    fd, index = _bounded(cg.acquire, "tests", ["x"], sleep=lambda s: time.sleep(0.05),
                         timeout_s=DEADLINE_S)
    try:
        assert not leaf.exists() and _dead(grand)
        assert not (_slots_dir() / "tests-0.json").exists() or \
            "cg_leaf" not in _holder_record()
    finally:
        cg.release("tests", index, fd)
    assert _leaves(root) == []


def test_record_with_recreated_leaf_is_empty_and_untouched(cg, tmp_path):
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    leaf = cg._make_leaf("tests", 0)
    sleeper = subprocess.Popen(["sleep", "300"])  # занятый лист подметанию (rmdir) не поддаётся
    (leaf / "cgroup.procs").write_text(str(sleeper.pid))
    try:
        rec = {"pid": 2 ** 22 + 7, "kind": "tests", "slot": 0, "cwd": "/", "cmd": "x",
               **cg._leaf_identity(leaf)}
        rec["cg_ino"] += 1  # «пересоздан»: другой inode
        (_slots_dir() / "tests-0.json").write_text(json.dumps(rec))
        assert cg._leaf_state(rec, "tests", 0).status == "empty"
        assert _bounded(cg._reap_orphan, "tests", 0) is True
        assert leaf.exists()  # чужой для записи лист не тронут
        assert not (_slots_dir() / "tests-0.json").exists()
        other = {**rec, "boot_id": "другая-загрузка", "cg_ino": os.stat(leaf).st_ino}
        assert cg._leaf_state(other, "tests", 0).status == "empty"
        assert sleeper.poll() is None  # и не убит
    finally:
        sleeper.kill()
        sleeper.wait(timeout=DEADLINE_S)
        _until(lambda: cg._leaf_populated(leaf) is False, "лист опустел")
        cg._remove_dirs(leaf)
    assert _leaves(root) == []


def test_leaf_events_read_error_means_busy_slot(cg, monkeypatch):
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    leaf = cg._make_leaf("tests", 0)
    try:
        rec = {"pid": 2 ** 22 + 7, "kind": "tests", "slot": 0, "cwd": "/", "cmd": "x",
               **cg._leaf_identity(leaf)}
        (_slots_dir() / "tests-0.json").write_text(json.dumps(rec))
        real = cg._read_small

        def broken(path, *a, **k):
            if Path(path).name == "cgroup.events":
                raise OSError("нет доступа")
            return real(path, *a, **k)

        monkeypatch.setattr(cg, "_read_small", broken)
        assert cg._leaf_state(rec, "tests", 0).status == "unknown"
        assert _bounded(cg._reap_orphan, "tests", 0) is False
        assert cg.free_slots("tests") == 0
        assert leaf.exists() and (_slots_dir() / "tests-0.json").exists()
        monkeypatch.setattr(cg, "_read_small", real)
        assert _bounded(cg._reap_orphan, "tests", 0) is True  # пустой лист: rmdir и слот
        assert not leaf.exists()
    finally:
        if leaf.exists():
            cg._remove_dirs(leaf)
    assert _leaves(root) == []


def test_forged_record_pointing_outside_prefix_is_not_touched(cg, tmp_path):
    victim = tmp_path / "hw-permit-test-fake"
    victim.mkdir()
    rec = {"pid": 2 ** 22 + 7, "proof": "cgroup", "cg_leaf": str(victim),
           "cg_ino": os.stat(victim).st_ino, "boot_id": cg._boot_id(), "uid": os.getuid()}
    assert cg._leaf_state(rec, "tests", 0).status == "unknown"  # вне корня cgroup
    rec["cg_leaf"] = "/sys/fs/cgroup/system.slice/orca-worker.service/main"
    assert cg._leaf_state(rec, "tests", 0).status == "unknown"  # чужое имя: main не трогаем
    assert victim.exists()


def test_helper_does_not_exec_when_holder_dies_before_start(cg, tmp_path):
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    leaf = cg._make_leaf("tests", 0)
    marker = tmp_path / "ran"
    env = os.environ.copy()
    try:
        proc, wfd, ready = cg._start_child(["sh", "-c", f"echo x > {marker}"], env, leaf)
        assert cg._await_entered(ready, DEADLINE_S) is True  # вошёл в лист
        assert str(proc.pid) in (leaf / "cgroup.procs").read_text().split()
        os.close(wfd)  # держатель «умер»: канал закрыт без «старта»
        assert proc.wait(timeout=DEADLINE_S) == 9
        assert not marker.exists()
        assert cg._wait_leaf_empty(leaf, DEADLINE_S) is True
    finally:
        cg._remove_dirs(leaf)
    assert _leaves(root) == []


def test_helper_that_cannot_enter_leaf_never_runs_command(cg, tmp_path):
    marker = tmp_path / "ran"
    bogus = tmp_path / "нет-такого-листа"
    proc, wfd, ready = cg._start_child(["sh", "-c", f"echo x > {marker}"], os.environ.copy(), bogus)
    try:
        assert cg._await_entered(ready, DEADLINE_S) is False
        assert proc.wait(timeout=DEADLINE_S) == 8
    finally:
        os.close(wfd)
    assert not marker.exists()


@needs_pidfd
def test_without_delegation_uses_group_path_with_proof_none(hw, tmp_path, cleanup, capsys):
    """Фикстура hw: «0::/synthetic.scope» — службы-предка нет, корня нет."""
    assert hw._delegated_root() is None
    holder, child, grand, pgid = _start_holder(
        hw, tmp_path, cleanup, CHILD + GRAND + "wait")
    rec = _holder_record()
    assert rec["proof"] == "none" and rec["pgid"] == pgid and "cg_leaf" not in rec
    holder.send_signal(signal.SIGTERM)
    assert holder.wait(timeout=DEADLINE_S) == 128 + signal.SIGTERM
    assert _dead(grand) and _slot_is_free(hw)
    out = capsys.readouterr()
    rc = _bounded(hw.run_result, "tests", ["true"])
    assert rc == (0, False)
    assert capsys.readouterr().err.count("cgroup не делегирован: очистка без доказательства") == 1


@pytest.mark.parametrize("content", [
    "0::/user.slice/user-1.slice/session-3.scope\n",  # нет *.service
    "",  # пусто
    "1:cpu:/x\n",  # не v2
])
def test_delegated_root_needs_service_ancestor(hw, tmp_path, monkeypatch, content):
    proc = tmp_path / "m"
    proc.write_text(content)
    monkeypatch.setattr(hw, "PROC_CGROUP", proc)
    assert hw._delegated_root() is None


def test_delegated_root_picks_nearest_service_and_checks_owner(hw, tmp_path, monkeypatch):
    root = tmp_path / "cg"
    svc = root / "system.slice" / "a.service"
    (svc / "main").mkdir(parents=True)
    (svc / "cgroup.procs").write_text("")
    proc = tmp_path / "m"
    proc.write_text("0::/system.slice/a.service/main\n")
    monkeypatch.setattr(hw, "PROC_CGROUP", proc)
    monkeypatch.setattr(hw, "CGROUP_ROOT", root)
    assert hw._delegated_root() == svc
    real = os.getuid
    monkeypatch.setattr(hw.os, "getuid", lambda: real() + 1)  # каталог чужого uid
    assert hw._delegated_root() is None


@needs_pidfd
def test_old_record_fields_are_ignored(hw, cleanup):
    """Записи r4/r5 (survivors, tree_cleanup_pending) читаются без падения."""
    victim = _spawn_group(cleanup)
    _write_record(hw, **_identity(hw, victim.pid), tree_cleanup_pending=True,
                  survivors=[{"pid": 1}, "мусор"])
    assert _bounded(hw._reap_orphan, "tests", 0) is True
    assert _dead(victim.pid)
    _write_record(hw, tree_cleanup_pending=True, survivors=[{"pid": 1}])  # без листа и группы
    assert hw._record_group_state(_holder_record(), "tests", 0) is None


def test_removed_machinery_is_gone(hw):
    for name in ("_enter_subreaper", "_drain_descendants", "_record_survivors",
                 "_terminate_survivors", "_descendants", "_group_state_once",
                 "_reap_until_echild"):
        assert not hasattr(hw, name), name


# --- Раунд 7 -----------------------------------------------------------------------

INNER_CODE = HOLDER_CODE.replace("m.run_result('tests',", "m.run_result('lane',")
NESTED_SCRIPT = (CHILD + "setsid sh -c 'trap \"\" TERM; echo $$ > \"$MARKS/grand.tmp\"; "
                 "mv \"$MARKS/grand.tmp\" \"$MARKS/grand\"; sleep 300' & wait")


def _kind_slot_free(mod, kind: str) -> bool:
    def probe() -> bool:
        fd, index = mod._free_slots(kind)
        if fd is None:
            return False
        mod.release(kind, index, fd)
        return True

    return _bounded(probe)


def _start_nested(cg, tmp_path, cleanup):
    """Внешний run_result(tests) -> python -> внутренний run_result(lane) -> setsid-внук."""
    cmd = [sys.executable, "-I", "-c", INNER_CODE, json.dumps(["sh", "-c", NESTED_SCRIPT])]
    holder, child, grand, _pg = _start_holder(cg, tmp_path, cleanup, "", cmd=cmd)
    lane_json = _slots_dir() / "lane-0.json"
    lane = _until(lambda: (lambda r: r if r.get("cg_leaf") else None)(
        json.loads(lane_json.read_text()) if lane_json.exists() else {}), "лист внутреннего")
    return holder, grand, Path(_holder_record()["cg_leaf"]), Path(lane["cg_leaf"]), lane


def test_nested_other_kind_leaf_lives_inside_outer_and_dies_with_it(cg, tmp_path, cleanup):
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    holder, grand, outer, inner, _lane = _start_nested(cg, tmp_path, cleanup)
    assert outer.parent == root and inner.parent == outer  # внутри, а не рядом
    assert str(grand) in (inner / "cgroup.procs").read_text().split()
    assert cg._leaf_populated(outer) is True  # populated внешнего учитывает вложенный
    holder.send_signal(signal.SIGTERM)
    assert holder.wait(timeout=DEADLINE_S) == 128 + signal.SIGTERM
    assert _dead(grand)
    assert not outer.exists() and not inner.exists() and _leaves(root) == []
    assert _kind_slot_free(cg, "tests") and _kind_slot_free(cg, "lane")


def test_nested_outer_holder_sigkill_slots_free_only_after_emptiness(cg, tmp_path, cleanup):
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    holder, grand, outer, inner, lane = _start_nested(cg, tmp_path, cleanup)
    holder.kill()
    holder.wait(timeout=DEADLINE_S)
    _until(lambda: not cg._alive(lane["pid"]), "смерть внутреннего держателя")
    assert not _dead(grand) and outer.exists() and inner.exists()  # внук пережил держателей
    assert cg._read_holder("tests", 0)["orphan"] is True
    assert cg._read_holder("lane", 0)["orphan"] is True  # слоты заняты, пока не пусто
    fd, index = _bounded(cg.acquire, "tests", ["x"], sleep=lambda s: time.sleep(0.05),
                         timeout_s=DEADLINE_S)
    try:
        assert _dead(grand) and not outer.exists() and not inner.exists()
        assert cg._read_holder("lane", 0) is None  # лист исчез вместе с внешним
    finally:
        cg.release("tests", index, fd)
    assert _leaves(root) == [] and _kind_slot_free(cg, "lane")


def _fake_service(hw, tmp_path, monkeypatch):
    """Подложный делегированный корень a.service рядом с чужим b.service."""
    cgroot = tmp_path / "fakecg"
    mine = cgroot / "system.slice" / "a.service"
    other = cgroot / "system.slice" / "b.service"
    for svc in (mine, other):
        (svc / "main").mkdir(parents=True)
        (svc / "cgroup.procs").write_text("")
    proc = tmp_path / "fakeproc"
    proc.write_text("0::/system.slice/a.service/main\n")
    monkeypatch.setattr(hw, "PROC_CGROUP", proc)
    monkeypatch.setattr(hw, "CGROUP_ROOT", cgroot)
    return mine, other


def _fake_leaf(path: Path, populated: int = 1) -> dict:
    path.mkdir(parents=True)
    (path / "cgroup.events").write_text(f"populated {populated}\nfrozen 0\n")
    return {"proof": "cgroup", "cg_leaf": str(path), "cg_ino": os.stat(path).st_ino,
            "boot_id": hw_boot(), "uid": os.getuid()}


def hw_boot():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


@pytest.mark.parametrize("where, tag", [
    ("other.service", "unknown"),  # чужой *.service того же uid
    ("build-tests-0-1-abcdef12", "unknown"),  # чужой префикс в своём корне
    ("hw-permit-lane-0-1-abcdef12", "unknown"),  # другой kind
    ("hw-permit-tests-1-1-abcdef12", "unknown"),  # другой слот
    ("hw-permit-tests-0-1-abcdef12", "busy"),  # контроль: правильное имя принимается
    ("main/hw-permit-tests-0-1-abcdef12", "unknown"),  # внутри не-листа (main)
])
def test_forged_record_is_only_honoured_for_own_slot_leaf(hw, tmp_path, monkeypatch, where, tag):
    mine, other = _fake_service(hw, tmp_path, monkeypatch)
    target = (other / "hw-permit-tests-0-1-abcdef12") if where == "other.service" \
        else mine / where
    rec = _fake_leaf(target)
    if tag == "busy":
        assert hw._leaf_check(rec, "tests", 0)[0] == "busy"  # контроль принимается
        return
    assert hw._leaf_state(rec, "tests", 0).status == "unknown"
    assert hw._terminate_leaf(rec, "tests", 0).status == "unknown"
    assert not (target / "cgroup.kill").exists() and target.exists()  # ничего не тронуто


LEAF_NAME = "hw-permit-tests-0-1-abcdef12"


def test_empty_leaf_of_sibling_runner_frees_the_slot(hw, tmp_path, monkeypatch):
    """Прогон отменён на другом раннере: запись мёртвая, лист пуст. Слот не должен ждать тот раннер."""
    mine, other = _fake_service(hw, tmp_path, monkeypatch)
    target = other / LEAF_NAME
    rec = _fake_leaf(target, populated=0)
    real_rmdir = os.rmdir

    def rmdir(path, **kwargs):  # в подложной cgroup файлы настоящие, ядро их не убирает
        if Path(path) == target:
            (target / "cgroup.events").unlink()
        real_rmdir(path, **kwargs)

    monkeypatch.setattr(hw.os, "rmdir", rmdir)
    assert hw._leaf_check(rec, "tests", 0)[0] == "drained"
    _write_record(hw, **rec)
    assert hw._read_holder("tests", 0)["orphan"] is True
    assert hw._reap_orphan("tests", 0) is True
    assert not target.exists() and not (_slots_dir() / "tests-0.json").exists()
    assert hw._read_holder("tests", 0) is None


def test_populated_leaf_of_sibling_runner_is_never_touched(hw, tmp_path, monkeypatch):
    mine, other = _fake_service(hw, tmp_path, monkeypatch)
    target = other / LEAF_NAME
    rec = _fake_leaf(target, populated=1)
    calls = []
    monkeypatch.setattr(hw, "_term_leaf", lambda *a: calls.append(a))
    state = hw._terminate_leaf(rec, "tests", 0)
    assert state.status == "unknown" and "соседнего раннера" in state.why
    assert calls == [] and not (target / "cgroup.kill").exists() and target.exists()


@pytest.mark.parametrize("where", [
    "other.slice/b.service/" + LEAF_NAME,  # другой родитель
    "system.slice/b.service/deep/" + LEAF_NAME,  # не прямо в сервисе
    "system.slice/b.scope/" + LEAF_NAME,  # не сервис
    "system.slice/b.service/hw-permit-tests-1-1-abcdef12",  # другой слот
    "system.slice/b.service/hw-permit-lane-0-1-abcdef12",  # другой вид
    "system.slice/b.service/build-tests-0-1-abcdef12",  # чужой префикс
])
def test_empty_foreign_leaf_outside_sibling_rule_stays_unknown(hw, tmp_path, monkeypatch, where):
    _fake_service(hw, tmp_path, monkeypatch)
    target = hw.CGROUP_ROOT / where
    rec = _fake_leaf(target, populated=0)
    assert hw._leaf_check(rec, "tests", 0)[0] == "unknown"
    assert hw._terminate_leaf(rec, "tests", 0).status == "unknown"
    assert target.exists()


@pytest.mark.parametrize("value", ["build", "x-hw-permit", "hw-permitX", "hw-permit-", "a/b"])
def test_leaf_prefix_cannot_replace_service_base(hw, monkeypatch, capsys, value):
    monkeypatch.setenv("HW_PERMIT_LEAF_PREFIX", value)
    mod = _load()
    assert mod._leaf_prefix() == "hw-permit"
    assert "HW_PERMIT_LEAF_PREFIX" in capsys.readouterr().err  # предупреждение
    monkeypatch.setenv("HW_PERMIT_LEAF_PREFIX", "hw-permit-test")
    assert mod._leaf_prefix() == "hw-permit-test"


def test_isolated_empty_orphan_is_swept_by_acquire(hw, tmp_path, monkeypatch):
    root, _ = _fake_service(hw, tmp_path, monkeypatch)
    monkeypatch.delenv("HW_PERMIT_LEAF_PREFIX", raising=False)
    assert hw._delegated_root() == root
    stale = root / "hw-permit-tests-0-1-abcdef12"
    _fake_leaf(stale, populated=0)
    assert hw._leaf_populated(stale) is False
    (stale / "cgroup.procs").write_text("")
    real_rmdir = os.rmdir

    def rmdir(path, **kwargs):
        if Path(path) == stale:
            (stale / "cgroup.events").unlink()
            (stale / "cgroup.procs").unlink()
        real_rmdir(path, **kwargs)

    monkeypatch.setattr(hw.os, "rmdir", rmdir)
    monkeypatch.setattr(hw, "resources", lambda kind: {
        "load_ok": True, "load1": 0, "cores": 1, "mem_ok": True,
        "cpu_ok": True, "cpu_psi": 0, "io_ok": True, "available_mib": 10**9,
    })
    fd, index = hw.acquire("tests", ["test"], timeout_s=5)
    try:
        assert fd is not None and index == 0
        assert not stale.exists()
    finally:
        hw.release("tests", index, fd)


def test_empty_orphan_leaf_without_record_is_swept_by_acquire(cg, tmp_path):
    root = cg._delegated_root()
    if cg._leaf_parent() != root:
        pytest.skip("прогон внутри листа hw-permit: подметание смотрит только делегированный корень")
    stale = cg._make_leaf("tests", 0)  # пустой, записи нет: держатель умер до записи
    other_slot, other_kind = cg._make_leaf("tests", 1), cg._make_leaf("lane", 0)
    busy = cg._make_leaf("tests", 0)
    sleeper = subprocess.Popen(["sleep", "300"])
    try:
        (busy / "cgroup.procs").write_text(str(sleeper.pid))
        assert not (_slots_dir() / "tests-0.json").exists()
        fd, index = _bounded(cg._free_slots, "tests")
        try:
            assert index == 0 and fd is not None
            assert not stale.exists()  # пустой подметён rmdir'ом
            assert busy.exists() and sleeper.poll() is None  # populated: не тронут, не убит
            assert other_slot.exists() and other_kind.exists()  # чужой слот и вид целы
        finally:
            cg.release("tests", index, fd)
    finally:
        sleeper.kill()
        sleeper.wait(timeout=DEADLINE_S)
        _until(lambda: cg._leaf_populated(busy) is False, "лист опустел")
        for leaf in (busy, other_slot, other_kind):
            cg._remove_dirs(leaf)
    assert _leaves(root) == []


# команда внутри листа создаёт обычную подгруппу `workers`, входит в неё и запускает
# run_result другого вида: новый лист обязан лечь внутрь внешнего, а не рядом с ним
WORKERS_CODE = (
    "import os\n"
    "line = next(l for l in open('/proc/self/cgroup') if l.startswith('0::'))\n"
    "cur = '/sys/fs/cgroup' + line[3:].strip()\n"
    "os.mkdir(cur + '/workers')\n"
    "open(cur + '/workers/cgroup.procs', 'w').write(str(os.getpid()))\n"
) + INNER_CODE


def test_nested_leaf_under_plain_subgroup_stays_inside_outer(cg, tmp_path, cleanup):
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    cmd = [sys.executable, "-I", "-c", WORKERS_CODE, json.dumps(["sh", "-c", NESTED_SCRIPT])]
    holder, _child, grand, _pg = _start_holder(cg, tmp_path, cleanup, "", cmd=cmd)
    lane_json = _slots_dir() / "lane-0.json"
    lane = _until(lambda: (lambda r: r if r.get("cg_leaf") else None)(
        json.loads(lane_json.read_text()) if lane_json.exists() else {}), "лист внутреннего")
    outer, inner = Path(_holder_record()["cg_leaf"]), Path(lane["cg_leaf"])
    assert outer.parent == root and inner.parent == outer / "workers"  # внутри, не соседом
    holder.kill()
    holder.wait(timeout=DEADLINE_S)
    _until(lambda: not cg._alive(lane["pid"]), "смерть внутреннего держателя")
    assert not _dead(grand) and outer.exists() and inner.exists()
    assert cg._read_holder("tests", 0)["orphan"] is True
    assert cg._read_holder("lane", 0)["orphan"] is True  # слоты заняты, пока не пусто
    fd, index = _bounded(cg.acquire, "tests", ["x"], sleep=lambda s: time.sleep(0.05),
                         timeout_s=DEADLINE_S)
    try:
        assert _dead(grand)
        assert not outer.exists() and not inner.exists() and not (outer / "workers").exists()
    finally:
        cg.release("tests", index, fd)
    assert _leaves(root) == [] and _kind_slot_free(cg, "lane") and _kind_slot_free(cg, "tests")


def test_leaf_parent_is_current_cgroup_below_a_leaf(hw, tmp_path, monkeypatch):
    mine, _other = _fake_service(hw, tmp_path, monkeypatch)
    (tmp_path / "fakeproc").write_text(
        "0::/system.slice/a.service/hw-permit-tests-0-100-abcdef12/workers\n")
    leaf = mine / "hw-permit-tests-0-100-abcdef12" / "workers"
    assert hw._leaf_parent() == leaf
    (tmp_path / "fakeproc").write_text("0::/system.slice/a.service/workers/deep\n")
    assert hw._leaf_parent() == mine  # листа выше нет: корень сервиса, как раньше


def test_leaf_path_needs_a_leaf_as_first_component(hw, tmp_path, monkeypatch):
    mine, _other = _fake_service(hw, tmp_path, monkeypatch)
    outer = mine / "hw-permit-tests-0-100-abcdef12"
    deep = outer / "workers" / "x" / "hw-permit-lane-0-101-12345678"
    assert hw._leaf_path_ok(deep, "lane", 0)  # лист в обычных подгруппах внутри листа
    assert not hw._leaf_path_ok(mine / "workers" / "hw-permit-lane-0-101-12345678", "lane", 0)
    rec = _fake_leaf(mine / "workers" / "hw-permit-tests-0-1-abcdef12")
    assert hw._leaf_state(rec, "tests", 0).status == "unknown"
    assert hw._terminate_leaf(rec, "tests", 0).status == "unknown"


def _recreate(path: Path) -> int:
    """Старый лист убран ядром, на его месте новый (другой inode); возвращает новый inode."""
    for child in path.iterdir():
        child.unlink()
    path.rmdir()
    path.mkdir()
    (path / "cgroup.events").write_text("populated 1\nfrozen 0\n")
    return os.stat(path).st_ino


def test_leaf_recreated_during_grace_is_not_killed_or_removed(hw, tmp_path, monkeypatch):
    mine, _other = _fake_service(hw, tmp_path, monkeypatch)
    leaf = mine / "hw-permit-tests-0-1-abcdef12"
    rec = _fake_leaf(leaf)
    monkeypatch.setattr(hw, "_kill_grace_s", lambda: 0.3)
    monkeypatch.setattr(hw, "_term_leaf", lambda fd, signum: None)
    seen = {}

    def tick():
        if not seen:  # лист пересоздан посреди grace
            seen["ino"] = _recreate(leaf)

    state = hw._terminate_leaf(rec, "tests", 0, tick=tick)
    # старый лист ядро удаляет только пустым: для СТАРОГО это «пусто»; новый не трогаем
    assert state.status == "empty" and seen["ino"] != rec["cg_ino"]
    assert leaf.is_dir() and os.stat(leaf).st_ino == seen["ino"]  # новый не удалён
    assert not (leaf / "cgroup.kill").exists()  # ему не писали


def test_leaf_recreated_before_kill_write_does_not_kill_new_leaf(hw, tmp_path, monkeypatch):
    mine, _other = _fake_service(hw, tmp_path, monkeypatch)
    leaf = mine / "hw-permit-tests-0-1-abcdef12"
    rec = _fake_leaf(leaf)
    monkeypatch.setattr(hw, "_kill_grace_s", lambda: 0.0)
    monkeypatch.setattr(hw, "_term_leaf", lambda fd, signum: None)
    real_wait = hw._wait_leaf_empty
    calls = []

    def wait(*args, **kwargs):
        calls.append(1)
        result = real_wait(*args, **kwargs)  # False: grace вышел, дальше запись cgroup.kill
        if len(calls) == 1:
            _recreate(leaf)
        return result

    monkeypatch.setattr(hw, "_wait_leaf_empty", wait)
    state = hw._terminate_leaf(rec, "tests", 0)
    assert state.status == "empty" and leaf.is_dir()
    assert not (leaf / "cgroup.kill").exists()  # dir_fd вёл в удалённый каталог


def test_unreadable_events_and_stat_error_keep_slot_busy(hw, tmp_path, monkeypatch):
    """_same_dir: EACCES при stat — «неизвестно», а не «лист удалён»: слот занят."""
    mine, _other = _fake_service(hw, tmp_path, monkeypatch)
    leaf = mine / "hw-permit-tests-0-1-abcdef12"
    rec = _fake_leaf(leaf)
    monkeypatch.setattr(hw, "_kill_grace_s", lambda: 0.0)
    monkeypatch.setattr(hw, "_term_leaf", lambda fd, signum: None)
    real_stat = os.stat

    def wait(leaf_, limit, tick=None, fd=None):  # чтение cgroup.events падает
        def deny(path, *a, **kw):
            if str(path) == str(leaf):
                raise PermissionError(13, "EACCES")
            return real_stat(path, *a, **kw)

        monkeypatch.setattr(os, "stat", deny)
        return None

    monkeypatch.setattr(hw, "_wait_leaf_empty", wait)
    state = hw._terminate_leaf(rec, "tests", 0)
    monkeypatch.setattr(os, "stat", real_stat)
    assert state.status == "unknown" and leaf.is_dir()
    assert hw._same_dir(leaf, rec["cg_ino"]) == "same"
    assert hw._same_dir(leaf / "nope", 1) == "gone"


def test_path_swapped_before_rmdir_is_not_removed(hw, tmp_path, monkeypatch):
    mine, _other = _fake_service(hw, tmp_path, monkeypatch)
    leaf = mine / "hw-permit-tests-0-1-abcdef12"
    rec = _fake_leaf(leaf, populated=0)
    (leaf / "cgroup.events").write_text("populated 1\nfrozen 0\n")
    monkeypatch.setattr(hw, "_term_leaf", lambda fd, signum: None)

    def wait(leaf_, limit, tick=None, fd=None):  # «опустел», но путь успели подменить
        _recreate(leaf_)
        return True

    monkeypatch.setattr(hw, "_wait_leaf_empty", wait)
    state = hw._terminate_leaf(rec, "tests", 0)
    assert state.status == "unknown" and leaf.is_dir()  # не удалён, слот остаётся занятым


@pytest.mark.parametrize("name", [
    "hw-permit-tests-0-1-abcdef12",
    "hw-permit-test-abcd1234-lane-3-77-0123abcd",
])
def test_leaf_name_accepts_known_shapes(hw, name):
    assert hw._is_leaf_name(name)


@pytest.mark.parametrize("name", [
    "hw-permit-!-0-0-abcdef12",  # не лист
    "hw-permit-tests-0-1-abcdef12\n",  # перевод строки в конце
    "hw-permit-tests-0-0-abcdef12",  # pid 0
    "hw-permit-bogus-0-1-abcdef12",  # неизвестный kind
    "hw-permit-tests--1-1-abcdef12",  # отрицательный слот
    "hw-permit-tests-0-1-ABCDEF12",  # hex только нижнего регистра
    "hw-permit-tests-0-1-abcdef1",  # короткий hex
    "hw-permit-Tests-0-1-abcdef12-tests-0-1-abcdef12",  # заглавные в префиксе
    "x-hw-permit-tests-0-1-abcdef12",  # чужое начало
])
def test_leaf_name_rejects_malformed(hw, name):
    assert not hw._is_leaf_name(name)
    assert not hw._leaf_name_ok(name, "tests", 0)


# --- Раунд 13: нет pidfd — не молчим, по номеру не сигналим; запас pids у хозяина ----------


def _drop_pidfd(monkeypatch, hw):
    monkeypatch.delattr(hw.os, "pidfd_open", raising=False)
    monkeypatch.delattr(hw.signal, "pidfd_send_signal", raising=False)
    assert not hasattr(hw.os, "pidfd_open") and not hasattr(hw.signal, "pidfd_send_signal")


def test_no_pidfd_group_path_is_unknown_and_signals_nobody(hw, cleanup, monkeypatch):
    victim = _spawn_group(cleanup)
    rec = _write_record(hw, **_identity(hw, victim.pid))

    def forbidden(*_a, **_k):
        raise AssertionError("сигнал по числу: killpg/os.kill запрещены")

    with monkeypatch.context() as m:
        _drop_pidfd(m, hw)
        m.setattr(hw.os, "killpg", forbidden)
        m.setattr(hw.os, "kill", forbidden)
        state = _bounded(hw._terminate_group, rec)
        assert state.status == "unknown" and "нет pidfd" in state.why
        assert hw._group_state(rec).status == "busy"
    assert victim.poll() is None and not _dead(victim.pid)


def test_no_pidfd_run_without_delegation_keeps_slot_busy_with_reason(hw, cleanup,
                                                                      monkeypatch, capsys):
    marker = Path(os.environ["HW_PERMIT_DIR"]).parent / "straggler"
    script = f"sleep 300 & echo $! > {marker}; exit 0"
    try:
        with monkeypatch.context() as m:
            _drop_pidfd(m, hw)
            assert _bounded(hw.run_result, "tests", ["sh", "-c", script]) == (0, False)
            err = capsys.readouterr().err
            assert "нет pidfd" in err and "слот остаётся занятым" in err
            assert hw.free_slots("tests") == 0  # внук жив, слот не отдан
            assert hw._read_holder("tests", 0)["group_status"] == "busy"
    finally:
        pid = _read_int(marker)
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def test_no_pidfd_leaf_skips_soft_signal_with_reason_and_kills_via_cgroup_kill(
        hw, cleanup, monkeypatch, tmp_path, capsys):
    victim = _spawn_group(cleanup)
    leaf = tmp_path / "leaf"
    leaf.mkdir()
    (leaf / "cgroup.procs").write_text(f"{victim.pid}\n")
    fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with monkeypatch.context() as m:
            _drop_pidfd(m, hw)
            hw._term_leaf(fd, signal.SIGTERM)
    finally:
        os.close(fd)
    assert victim.poll() is None  # мягкий сигнал не ушёл, и по номеру тоже
    assert "нет pidfd: мягкий сигнал пропущен" in capsys.readouterr().err


def test_no_pidfd_real_leaf_is_emptied_by_cgroup_kill(cg, tmp_path, monkeypatch, capsys):
    root = cg._leaf_parent()  # внутри внешнего листа прогона, если мы в нём
    _drop_pidfd(monkeypatch, cg)
    script = "trap '' TERM; sleep 300 & exit 0"  # внук переживает команду и глушит TERM
    assert _bounded(cg.run_result, "tests", ["sh", "-c", script], limit=DEADLINE_S) == (0, False)
    assert _leaves(root) == []
    assert "нет pidfd: мягкий сигнал пропущен" in capsys.readouterr().err
    assert _slot_is_free(cg)


def test_pids_headroom_reads_limits_up_to_top_and_skips_when_tight(tmp_path):
    top = tmp_path / "top"
    mid = top / "mid"
    leaf = mid / "leaf"
    leaf.mkdir(parents=True)

    def put(d, mx, cur):
        (d / "pids.max").write_text(f"{mx}\n")
        (d / "pids.current").write_text(f"{cur}\n")

    put(leaf, "max", 5)
    put(mid, 3000, 2900)   # запас 100 у предка
    put(top, 4000, 10)
    assert _pids_headroom(leaf, top) == 100
    with pytest.raises(pytest.skip.Exception, match="запас pids 100"):
        _skip_if_pids_tight(leaf, top)
    put(mid, 3000, 100)    # запас 2900, у top 3990
    assert _pids_headroom(leaf, top) == 2900
    _skip_if_pids_tight(leaf, top)  # не пропускает
    # выше top не поднимаемся: тесный предок за top не считается
    put(top.parent, 1100, 1099)
    assert _pids_headroom(leaf, top) == 2900
    # нет файлов / «max» везде — лимита нет, пропуска нет
    assert _pids_headroom(tmp_path / "nowhere", tmp_path / "nowhere") is None


def test_fork_storm_in_cgroup_tests_is_capped():
    assert FORKER_MAX <= 200 and f"-lt {FORKER_MAX} ]" in FORKER
    assert FORK_LOOP_MAX <= 300


def test_cleanup_confirmation_is_opt_in_and_reflects_the_actual_child_result(hw):
    stats = {"clean": None}
    assert _bounded(hw.run_result, "tests", [sys.executable, "-c", "pass"],
                    stats=stats) == (0, False)
    assert stats["clean"] is True
    assert _slot_is_free(hw)
