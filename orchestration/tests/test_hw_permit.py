"""Тесты пропуска на тяжёлую работу (наряд hw-permit).

Слоты изолируются подложным каталогом HW_PERMIT_DIR; числа слотов и порог
ресурсов подменяются окружением, чтобы тесты не зависели от машины.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
MODULE = REPO / "orchestration" / "hw_permit.py"


def _load():
    spec = importlib.util.spec_from_file_location("hw_permit_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def hw(tmp_path, monkeypatch):
    # These are local slot and reentry scenarios, even on a GitHub runner.
    # An inherited CI identity makes the three synthetic holders compete as
    # heavy CI jobs during real host pressure. CI contention has its own suite.
    for key in ("GITHUB_ACTIONS", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "HW_PERMIT_PRIORITY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    # Complete isolated hierarchy: unknown memory no longer grants admission.
    root = tmp_path / "cgroup"
    leaf = root / "synthetic.scope"
    leaf.mkdir(parents=True)
    for name, value in (("high", "max"), ("max", "max"), ("current", "0")):
        (leaf / f"memory.{name}").write_text(value)
    proc = tmp_path / "membership"
    proc.write_text("0::/synthetic.scope\n")
    monkeypatch.setenv("HW_PERMIT_CGROUP_ROOT", str(root))
    monkeypatch.setenv("HW_PERMIT_PROC_CGROUP", str(proc))
    # Воркер наряда mem-reaper: гейт гоняется под `hw-permit run`, который
    # ставит детям HW_PERMIT_HELD — быстрый путь повторного входа не должен
    # действовать внутри юнит-тестов модуля.
    monkeypatch.delenv("HW_PERMIT_HELD", raising=False)
    monkeypatch.setenv("HW_PERMIT_SLOTS_TESTS", "3")
    monkeypatch.setenv("HW_PERMIT_SLOTS_LANES", "12")
    monkeypatch.setenv("HW_PERMIT_SLOTS_REVIEW", "6")
    # Ресурсы тестовой машины не должны решать исход: порог памяти — 1 МБ,
    # потолок нагрузки — огромный (проверки памяти — отдельным тестом).
    monkeypatch.setenv("HW_PERMIT_MIN_MEM_MB", "1")
    monkeypatch.setenv("HW_PERMIT_MAX_LOAD_PER_CORE", "10000")
    return _load()


def _holder(hw, kind, index, cmd="спящая панель"):
    """Занимает слот отдельным живым процессом, возвращает его pid.

    Наряд mem-reaper RC5: ребёнок сразу после старта ставит
    prctl(PR_SET_PDEATHSIG, SIGKILL) — авария теста не оставляет сироту,
    держащего слот.
    """
    code = (
        "import ctypes,importlib.util,os,time,signal;"
        "ctypes.CDLL('libc.so.6',use_errno=True).prctl(1,signal.SIGKILL);"
        "os._exit(9) if os.getppid()==1 else None;"
        f"spec=importlib.util.spec_from_file_location('h',{str(MODULE)!r});"
        f"spec=importlib.util.spec_from_file_location('h',{str(MODULE)!r});"
        "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
        f"fd,i=m.acquire({kind!r},[{cmd!r}],announce=None);"
        "os.kill(os.getpid(), signal.SIGSTOP);"
        f"m.release({kind!r},i,fd)"
    )
    proc = subprocess.Popen([sys.executable, "-c", code])
    slot = Path(os.environ["HW_PERMIT_DIR"]) / f"{kind}-{index}.json"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if slot.exists():
            break
        time.sleep(0.05)
    else:
        proc.kill()
        pytest.fail("держатель не записал JSON")
    return proc


# --- Третий держатель tests ждёт, пока держат двое -----------------------------


def test_fourth_tests_holder_waits_while_three_hold(hw):
    proc1 = _holder(hw, "tests", 0)
    proc2 = _holder(hw, "tests", 1)
    proc3 = _holder(hw, "tests", 2)
    try:
        runs = []
        code = (
            f"import importlib.util,sys;spec=importlib.util.spec_from_file_location('h',{str(MODULE)!r});"
            "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
            "sys.exit(m.cmd_run('tests',['true']))"
        )
        started = time.monotonic()
        fourth = subprocess.Popen([sys.executable, "-c", code])
        time.sleep(3)
        # Четвёртый ещё держится: все три слота заняты, его JSON нет среди держателей.
        assert fourth.poll() is None, "четвёртый стартовал, не дождавшись слота"
        holders = sorted(p.name for p in Path(os.environ["HW_PERMIT_DIR"]).glob("tests-*.json"))
        assert holders == ["tests-0.json", "tests-1.json", "tests-2.json"]
        waiters = list((Path(os.environ["HW_PERMIT_DIR"]) / "tests.waiters").glob("*.json"))
        assert len(waiters) == 1
        proc3.send_signal(signal.SIGCONT)
        proc3.wait(timeout=10)
        assert fourth.wait(timeout=10) == 0  # стартовал после освобождения
        runs.append(time.monotonic() - started)
        assert runs[0] >= 3
    finally:
        for proc in (proc1, proc2, proc3):
            proc.kill()
            proc.wait()


# --- kill -9 держателя отпускает ждущего за ≤5 с ------------------------------


def test_killed_holder_releases_waiter_within_five_seconds(hw):
    proc1 = _holder(hw, "tests", 0)
    proc2 = _holder(hw, "tests", 1)
    proc3 = _holder(hw, "tests", 2)
    try:
        code = (
            f"import importlib.util,sys;spec=importlib.util.spec_from_file_location('h',{str(MODULE)!r});"
            "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
            "sys.exit(m.cmd_run('tests',['true']))"
        )
        fourth = subprocess.Popen([sys.executable, "-c", code])
        time.sleep(2)
        assert fourth.poll() is None
        proc1.kill()  # kill -9: flock освобождает ядро
        proc1.wait(timeout=5)
        started = time.monotonic()
        assert fourth.wait(timeout=5) == 0, "ждущий не стартовал за 5 с"
        assert time.monotonic() - started <= 5
    finally:
        for proc in (proc1, proc2, proc3):
            proc.kill()
            proc.wait()


# --- Мёртвая запись держателя чистится ---------------------------------------


def test_dead_holder_record_is_ignored_and_cleaned(hw):
    slot_dir = Path(os.environ["HW_PERMIT_DIR"])
    slot_dir.mkdir(parents=True, exist_ok=True)
    dead = {
        "pid": 999999999,
        "cwd": "/куда-то",
        "cmd": "мёртвая панель",
        "started": "2000-01-01T00:00:00+0000",
    }
    (slot_dir / "tests-0.json").write_text(json.dumps(dead), encoding="utf-8")
    mod = hw
    assert mod._read_holder("tests", 0) is None
    assert not (slot_dir / "tests-0.json").exists()


# --- status показывает держателей, ждущих, нагрузку и память -----------------


def test_status_shows_holders_waiters_load_and_memory(hw, capsys):
    proc = _holder(hw, "tests", 0)
    proc2 = _holder(hw, "tests", 1)
    proc3 = _holder(hw, "tests", 2)
    waiter = None
    try:
        code = (
            f"import importlib.util,time;spec=importlib.util.spec_from_file_location('h',{str(MODULE)!r});"
            "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
            "m.acquire('tests',['четвёртая панель'])"
        )
        waiter = subprocess.Popen([sys.executable, "-c", code])
        time.sleep(2)
        assert waiter.poll() is None, "четвёртая панель не должна была стартовать"
        assert hw.cmd_status() == 0  # код 0 всегда
        out = capsys.readouterr().out
        assert "нагрузка" in out and "память" in out
        assert "слот 0: pid" in out and "спящая панель" in out
        assert "ждёт: pid" in out and "четвёртая панель" in out
    finally:
        for proc in (proc, proc2, proc3):
            proc.kill()
            proc.wait()
        if waiter is not None:
            waiter.kill()
            waiter.wait()


# --- Гонка: запись ожидающего исчезает между glob и чтением -------------------


def test_status_survives_waiter_json_vanishing_mid_read(hw, capsys, monkeypatch):
    """Гонка из вердикта attempt 1: если JSON ожидающего исчезает между glob и
    чтением/stat, status обязан ответить кодом 0, а не FileNotFoundError.
    Возврат attempt 1, HEAD ce6e05b.
    """
    slot_dir = Path(os.environ["HW_PERMIT_DIR"])
    wdir = slot_dir / "tests.waiters"
    wdir.mkdir(parents=True)
    vanishing = wdir / "1.json"
    vanishing.write_text(
        json.dumps({"pid": os.getpid(), "cwd": "/tmp", "cmd": "исчезнувший", "kind": "tests"}),
        encoding="utf-8",
    )
    (wdir / "2.json").write_text(
        json.dumps({"pid": os.getpid(), "cwd": "/tmp", "cmd": "живой", "kind": "tests"}),
        encoding="utf-8",
    )
    real_read_text = Path.read_text

    def vanish_after_read(self, *args, **kwargs):
        out = real_read_text(self, *args, **kwargs)
        vanishing.unlink(missing_ok=True)  # процесс стартовал/умер во время чтения
        return out

    monkeypatch.setattr(Path, "read_text", vanish_after_read)
    assert hw.cmd_status() == 0
    out = capsys.readouterr().out
    assert "живой" in out and "исчезнувший" not in out


# --- Гонка: запись исчезает при сортировке — живой ждущий не скрывается -------


def test_status_survives_waiter_json_vanishing_at_sort(hw, capsys, monkeypatch):
    """Возврат attempt 2 (HEAD 7caf68e): если одна запись ждущего исчезает между
    glob и stat при сортировке, status обязан показать ОСТАЛЬНЫХ живых ждущих,
    а не вернуть пустой список; код 0 сохраняется.
    """
    slot_dir = Path(os.environ["HW_PERMIT_DIR"])
    wdir = slot_dir / "tests.waiters"
    wdir.mkdir(parents=True)
    vanishing = wdir / "1.json"
    vanishing.write_text(
        json.dumps({"pid": os.getpid(), "cwd": "/tmp", "cmd": "исчезнувший", "kind": "tests"}),
        encoding="utf-8",
    )
    (wdir / "2.json").write_text(
        json.dumps({"pid": os.getpid(), "cwd": "/tmp", "cmd": "живой", "kind": "tests"}),
        encoding="utf-8",
    )
    real_stat = Path.stat

    def racing_stat(self, *args, **kwargs):
        if self == vanishing:  # исчезла при сортировке, не при чтении /proc/meminfo
            vanishing.unlink(missing_ok=True)
            raise FileNotFoundError(2, "нет файла", str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", racing_stat)
    assert hw.cmd_status() == 0
    out = capsys.readouterr().out
    assert "живой" in out and "исчезнувший" not in out


# --- Порядок очереди: «впереди N» считает только вставших раньше --------------


def test_ahead_counts_only_earlier_waiters(hw):
    """Возврат attempt 3 (HEAD 5205eb4): первый ждущий при одном более позднем
    обязан видеть «впереди 0», поздний — «впереди 1»; len(waiters)-1 давал 1 и 1.
    """
    slot_dir = Path(os.environ["HW_PERMIT_DIR"])
    wdir = slot_dir / "tests.waiters"
    wdir.mkdir(parents=True)
    first = wdir / "1.json"
    first.write_text(json.dumps({"pid": os.getpid(), "cmd": "первый"}), encoding="utf-8")
    time.sleep(0.02)  # mtime различим
    second = wdir / "2.json"
    second.write_text(json.dumps({"pid": os.getpid(), "cmd": "второй"}), encoding="utf-8")
    assert hw._ahead("tests", first) == 0
    assert hw._ahead("tests", second) == 1


def test_ahead_ignores_dead_earlier_record(hw):
    """Возврат attempt 4 (HEAD 3377381): мёртвая запись с более ранним mtime не
    считается впереди — единственный живой ждущий видит «впереди 0», как и
    показывает status, который мёртвую запись чистит.
    """
    slot_dir = Path(os.environ["HW_PERMIT_DIR"])
    wdir = slot_dir / "tests.waiters"
    wdir.mkdir(parents=True)
    dead = wdir / "1.json"
    dead.write_text(
        json.dumps({"pid": 999999999, "cwd": "/tmp", "cmd": "мёртвый"}), encoding="utf-8"
    )
    time.sleep(0.02)
    alive = wdir / "2.json"
    alive.write_text(
        json.dumps({"pid": os.getpid(), "cwd": "/tmp", "cmd": "живой"}), encoding="utf-8"
    )
    assert hw._ahead("tests", alive) == 0  # мёртвый раньше — не считается впереди
    assert hw._ahead("tests", dead) == 0  # живой позже — тоже не впереди мёртвого


# --- permit(kind) как контекстный менеджер ------------------------------------


def test_permit_context_manager_holds_and_releases(hw):
    with hw.permit("tests") as index:
        assert index in (0, 1)
        holder = hw._read_holder("tests", index)
        assert holder is not None and holder["pid"] == os.getpid()
    assert hw._read_holder("tests", index) is None


# --- Ресурсные условия ---------------------------------------------------------


@pytest.mark.parametrize("boot_seconds", [0.0, 3600.0])
def test_start_waits_for_memory_and_load(hw, tmp_path, monkeypatch, capsys, boot_seconds):
    monkeypatch.setattr(hw.time, "monotonic", lambda: boot_seconds)
    monkeypatch.setenv("HW_PERMIT_MIN_MEM_MB", "999999")  # памяти всегда мало
    sleeps = []
    state = {"n": 0}

    def fake_resources(kind=None):
        state["n"] += 1
        base = dict(available_mb=10, load1=1.0, cores=12, mem_ok=False, load_ok=True)
        if state["n"] > 2:
            base.update(available_mb=999999, mem_ok=True)
        return base

    monkeypatch.setattr(hw, "resources", fake_resources)
    monkeypatch.setattr(hw.time, "sleep", lambda s: sleeps.append(s))
    fd, index = hw.acquire("tests", ["команда"])
    hw.release("tests", index, fd)
    assert len(sleeps) >= 2  # ждал, пока ресурсы не появятся
    err = capsys.readouterr().err
    assert err.count("жду слот tests") == 1 and "нагрузка" in err and "память" in err


def test_slot_counts_come_from_one_place_and_env(hw, monkeypatch):
    assert hw.SLOTS == {"tests": 3, "lane": 12, "review": 6}  # п.14: 3 слота tests (владелец)
    monkeypatch.setenv("HW_PERMIT_SLOTS_TESTS", "5")
    monkeypatch.setenv("HW_PERMIT_SLOTS_LANES", "1")
    monkeypatch.setenv("HW_PERMIT_SLOTS_REVIEW", "2")
    fresh = _load()
    assert fresh.SLOTS == {"tests": 5, "lane": 1, "review": 2}


def test_default_quotas_lane_18_review_6_separate(monkeypatch):
    """Наряд permit-review-quota (19.10): lane 16→18, review — своя квота."""
    monkeypatch.delenv("HW_PERMIT_SLOTS_LANES", raising=False)
    monkeypatch.delenv("HW_PERMIT_SLOTS_REVIEW", raising=False)
    monkeypatch.delenv("HW_PERMIT_SLOTS_TESTS", raising=False)
    fresh = _load()
    assert fresh.SLOTS == {"tests": 3, "lane": 18, "review": 6}
    assert "review" in fresh.KINDS


# --- Повторный вход: потомок держателя слота не ждёт своего же взаимного
# исключения (наряд permit-reentrant, инцидент 24.09) --------------------------


def test_slot_held_by_ancestor_ignores_non_ancestor_holder(hw):
    """Посторонний живой процесс, записанный держателем слота, — не предок
    текущего вызова; _slot_held_by_ancestor обязана вернуть None, иначе
    посторонний получил бы чужой пропуск."""
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        slot_dir = Path(os.environ["HW_PERMIT_DIR"])
        slot_dir.mkdir(parents=True, exist_ok=True)
        (slot_dir / "tests-0.json").write_text(
            json.dumps(
                {
                    "pid": other.pid,
                    "cwd": "/tmp",
                    "cmd": "чужой держатель",
                    "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                }
            ),
            encoding="utf-8",
        )
        assert hw._slot_held_by_ancestor("tests") is None
    finally:
        other.kill()
        other.wait()


def test_nested_permit_release_does_not_free_ancestor_slot(hw, monkeypatch):
    """Выход из вложенного permit (acquire вернул fd=None, чужой слот предка)
    не имеет права освободить слот предка — release() обязана отличать «не
    занимали» от «держим и освобождаем»."""
    slot_dir = Path(os.environ["HW_PERMIT_DIR"])
    slot_dir.mkdir(parents=True, exist_ok=True)
    holder_path = slot_dir / "tests-0.json"
    holder_path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "cwd": "/tmp",
                "cmd": "предок",
                "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(hw, "_slot_held_by_ancestor", lambda kind: 0)
    with hw.permit("tests") as index:
        assert index == 0
    assert holder_path.exists(), "release вложенного permit стёр слот предка"


_INNER_SCRIPT_TEMPLATE = """\
import importlib.util, json, os, pathlib, sys
pathlib.Path({pid_path!r}).write_text(str(os.getpid()))
spec = importlib.util.spec_from_file_location('h', {module!r})
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
fd, i = m.acquire('tests', ['потомок'], announce=None)
pathlib.Path({result_path!r}).write_text(json.dumps({{'fd_none': fd is None, 'index': i}}))
if fd is not None:
    m.release('tests', i, fd)
"""

_OUTER_SCRIPT_TEMPLATE = """\
import importlib.util, subprocess, sys
spec = importlib.util.spec_from_file_location('h', {module!r})
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
fd, i = m.acquire('tests', ['внешний держатель'], announce=None)
proc = subprocess.run([sys.executable, {inner_script!r}])
m.release('tests', i, fd)
sys.exit(proc.returncode)
"""


def test_descendant_of_holder_gets_pass_without_new_slot(hw, tmp_path):
    """Сквозной прогон инцидента 24.09: оба слота tests заняты внешними
    держателями (один из них — предок третьего вызова), третий — потомок
    одного из держателей. Он обязан получить пропуск сразу (fd is None), не
    занимая слот и не дожидаясь освобождения; иначе — взаимоблокировка,
    Synthetic queue contention on an isolated runner."""
    other = _holder(hw, "tests", 0, cmd="чужой держатель")
    inner_pid_path = tmp_path / "inner.pid"
    result_path = tmp_path / "inner_result.json"
    inner_script = tmp_path / "inner.py"
    inner_script.write_text(
        _INNER_SCRIPT_TEMPLATE.format(
            pid_path=str(inner_pid_path), module=str(MODULE), result_path=str(result_path)
        ),
        encoding="utf-8",
    )
    outer_script = tmp_path / "outer.py"
    outer_script.write_text(
        _OUTER_SCRIPT_TEMPLATE.format(module=str(MODULE), inner_script=str(inner_script)),
        encoding="utf-8",
    )
    outer_proc = subprocess.Popen([sys.executable, str(outer_script)])
    try:
        try:
            rc = outer_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            if inner_pid_path.exists():
                try:
                    os.kill(int(inner_pid_path.read_text().strip()), signal.SIGKILL)
                except (OSError, ValueError):
                    pass
            outer_proc.kill()
            outer_proc.wait()
            pytest.fail(
                "потомок держателя завис в ожидании — проверка предков "
                "(_slot_held_by_ancestor) не сработала, взаимоблокировка"
            )
        assert rc == 0
        assert result_path.exists(), "потомок не записал результат"
        data = json.loads(result_path.read_text(encoding="utf-8"))
        assert data["fd_none"] is True, "потомок держателя обязан получить пропуск без своего слота"
    finally:
        other.kill()
        other.wait()


def test_holder_child_sets_pdeathsig():
    """Наряд mem-reaper RC5: общая фикстура _holder не оставляет сироту —
    ребёнок ставит PR_SET_PDEATHSIG сразу после старта."""
    import inspect
    source = inspect.getsource(_holder)
    assert "prctl(1,signal.SIGKILL)" in source, "держатель без PDEATHSIG сиротеет при аварии теста"


# --- Наряд svyaz-board-automerge: таймаут ожидания слота -----------------------
# Все процессы теста (держатель, ждущий, CLI) видят ОДИН слот: главный процесс —
# monkeypatch.setitem(hw.SLOTS, ...), подпроцессы — env HW_PERMIT_SLOTS_TESTS=1
# (они загружают модуль заново со своим окружением).


def _one_slot_holder(cmd="держатель единственного слота"):
    """Живой держатель tests-0 при SLOTS_TESTS=1 (env подпроцессу задаём сами)."""
    code = (
        "import ctypes,importlib.util,os,time,signal;"
        "ctypes.CDLL('libc.so.6',use_errno=True).prctl(1,signal.SIGKILL);"
        "os._exit(9) if os.getppid()==1 else None;"
        f"spec=importlib.util.spec_from_file_location('h',{str(MODULE)!r});"
        "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
        f"fd,i=m.acquire('tests',[{cmd!r}],announce=None);"
        "os.kill(os.getpid(), signal.SIGSTOP);"
        "m.release('tests',i,fd)"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code],
        env=dict(os.environ, HW_PERMIT_SLOTS_TESTS="1"),
    )


def _wait_slot_taken(slot_dir: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (slot_dir / "tests-0.json").exists():
            return
        time.sleep(0.05)
    pytest.fail("держатель не занял tests-0")


def test_acquire_timeout_raises_permittimeout_with_kind_and_seconds(hw, monkeypatch):
    """timeout_s=2 при занятом единственном слоте: PermitTimeout c kind, числом
    ждавших секунд, держателем и очередью; не мгновенный отказ, не зависание."""
    monkeypatch.setitem(hw.SLOTS, "tests", 1)
    holder = _one_slot_holder()
    try:
        _wait_slot_taken(Path(os.environ["HW_PERMIT_DIR"]))
        started = time.monotonic()
        with pytest.raises(hw.PermitTimeout) as excinfo:
            hw.acquire("tests", ["второй полный набор"], announce=None, timeout_s=2)
        waited = time.monotonic() - started
        assert waited >= 1.5, f"отказался мгновенно ({waited:.1f} с), а не ждал"
        assert waited <= 15, f"затянулось на {waited:.1f} с — не таймаут 2 с"
        message = str(excinfo.value)
        assert "tests" in message, "сообщение обязано называть вид kind"
        assert "ждали" in message, "сообщение обязано называть число ждавших секунд"
        assert "слот 0: pid" in message, "сообщение обязано называть держателя"
        assert "впереди" in message
    finally:
        holder.kill()
        holder.wait()


def test_acquire_without_timeout_still_waits_forever(hw, monkeypatch):
    """Без timeout_s — прежнее поведение: ждёт бесконечно, не отказывает."""
    monkeypatch.setitem(hw.SLOTS, "tests", 1)
    holder = _one_slot_holder()
    waiter = None
    try:
        _wait_slot_taken(Path(os.environ["HW_PERMIT_DIR"]))
        code = (
            f"import importlib.util;spec=importlib.util.spec_from_file_location('h',{str(MODULE)!r});"
            "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
            "m.acquire('tests',['ждущий без таймаута'],announce=None)"
        )
        waiter = subprocess.Popen(
            [sys.executable, "-c", code],
            env=dict(os.environ, HW_PERMIT_SLOTS_TESTS="1"),
        )
        time.sleep(3)
        assert waiter.poll() is None, "ждущий без timeout_s не должен отказываться"
    finally:
        holder.kill()
        holder.wait()
        if waiter is not None:
            waiter.kill()
            waiter.wait()


def test_cli_timeout_flag_returns_124_with_message_not_traceback(hw):
    """`hw_permit.py run --timeout 2` при занятом слоте: rc 124, понятное
    сообщение в stderr с видом kind, без голого traceback."""
    holder = _one_slot_holder()
    try:
        _wait_slot_taken(Path(os.environ["HW_PERMIT_DIR"]))
        proc = subprocess.run(
            [sys.executable, str(MODULE), "run", "--kind", "tests",
             "--timeout", "2", "--", "true"],
            capture_output=True, text=True, timeout=60,
            env=dict(os.environ, HW_PERMIT_SLOTS_TESTS="1"),
        )
        assert proc.returncode == 124, f"rc={proc.returncode}, stderr={proc.stderr}"
        assert "error:" in proc.stderr and "tests" in proc.stderr
        assert "ждали" in proc.stderr
        assert "Traceback" not in proc.stderr, "голый traceback вместо сообщения"
    finally:
        holder.kill()
        holder.wait()


def test_cmd_run_timeout_returns_124_and_skips_command(hw, monkeypatch):
    """cmd_run(timeout_s=…) переводит PermitTimeout в rc 124; команда не звалась."""
    monkeypatch.setitem(hw.SLOTS, "tests", 1)
    holder = _one_slot_holder()
    try:
        _wait_slot_taken(Path(os.environ["HW_PERMIT_DIR"]))
        ran = []

        def fake_run(cmd, *args, **kwargs):
            ran.append(cmd)
            raise AssertionError("команда не должна стартовать без слота")

        monkeypatch.setattr(hw.subprocess, "run", fake_run)
        rc = hw.cmd_run("tests", ["не-должно-стартовать"], timeout_s=1)
        assert rc == 124
        assert ran == []
    finally:
        holder.kill()
        holder.wait()


# --- Наряд permit-review-quota: квота проверяющих отдельна от воркеров ---------


def test_review_quota_is_not_taken_from_lane_slots(hw):
    """Все lane-слоты заняты — панель проверяющего всё равно берёт review."""
    held = [hw.acquire("lane", ["воркер"], announce=None) for _ in range(hw.SLOTS["lane"])]
    try:
        fd, index = hw.acquire("review", ["панель проверяющего"], announce=None, timeout_s=5)
        assert index is not None and 0 <= index < hw.SLOTS["review"]
        assert hw._read_holder("review", index)["cmd"] == "панель проверяющего"
        hw.release("review", index, fd)
    finally:
        for fd, index in held:
            hw.release("lane", index, fd)


def test_review_quota_limit_is_its_own_and_lane_limit_unchanged(hw):
    """Лимит review — свой (HW_PERMIT_SLOTS_REVIEW); занятый review не отнимает lane."""
    taken = [hw.acquire("review", ["проверка"], announce=None) for _ in range(hw.SLOTS["review"])]
    try:
        fd, index = hw.acquire("lane", ["воркер"], announce=None, timeout_s=5)
        assert index is not None
        hw.release("lane", index, fd)
    finally:
        for fd, index in taken:
            hw.release("review", index, fd)


# --- Наряд lane-slot-reserve: резерв слота до подъёма полосы --------------------


def _lane_env(slots: int) -> dict:
    return dict(os.environ, HW_PERMIT_SLOTS_LANES=str(slots))


def _one_lane_holder(cmd="держатель lane"):
    """Живой держатель lane-0 при HW_PERMIT_SLOTS_LANES=1 (env подпроцессу)."""
    code = (
        "import ctypes,importlib.util,os,time,signal;"
        "ctypes.CDLL('libc.so.6',use_errno=True).prctl(1,signal.SIGKILL);"
        "os._exit(9) if os.getppid()==1 else None;"
        f"spec=importlib.util.spec_from_file_location('h',{str(MODULE)!r});"
        "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
        f"fd,i=m.acquire('lane',[{cmd!r}],announce=None);"
        "os.kill(os.getpid(), signal.SIGSTOP);"
        "m.release('lane',i,fd)"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code], env=_lane_env(1),
    )


def _reserve_cli(slots: int, owner="l106") -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(MODULE), "reserve", "--kind", "lane",
         "--ttl", "600", "--owner", owner],
        capture_output=True, text=True, timeout=60, env=_lane_env(slots),
    )


def test_no_slot_refuses_reserve_with_one_line_and_nothing_created(hw):
    """Нет свободного слота — rc 3, одна строка, резерва нет (Objective 1, 4)."""
    holder = _one_lane_holder()
    try:
        slot_dir = Path(os.environ["HW_PERMIT_DIR"])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if (slot_dir / "lane-0.json").exists():
                break
            time.sleep(0.05)
        else:
            pytest.fail("держатель не занял lane-0")
        proc = _reserve_cli(1)
        assert proc.returncode == 3, f"rc={proc.returncode}, stderr={proc.stderr}"
        lines = [line for line in proc.stderr.strip().splitlines() if line.strip()]
        assert len(lines) == 1, f"строк {len(lines)}: {lines}"
        assert "1/1 занято" in lines[0] and "резервов 0" in lines[0]
        assert not (slot_dir / "reservations").exists(), "резерв создан при отказе"
    finally:
        holder.kill()
        holder.wait()


def test_reserve_grants_token_and_pins_the_slot(hw):
    """Место есть — token, rc 0; резерв зажимает слот: чужой run без токена ждёт."""
    proc = _reserve_cli(1)
    assert proc.returncode == 0, f"rc={proc.returncode}, stderr={proc.stderr}"
    token = proc.stdout.strip()
    assert re.fullmatch(r"[0-9a-f]{32}", token)
    rdir = Path(os.environ["HW_PERMIT_DIR"]) / "reservations"
    files = list(rdir.glob("*.json"))
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["kind"] == "lane" and data["owner"] == "l106"
    assert data["slot"] == 0 and isinstance(data["pid"], int)
    # резерв виден другому как занятый: run без токена не стартует
    other = subprocess.Popen(
        [sys.executable, str(MODULE), "run", "--kind", "lane", "--", "true"],
        env=_lane_env(1), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(2)
        assert other.poll() is None, "run без токена взял зарезервированный слот"
    finally:
        other.kill()
        other.wait()
    # а claim по живому токену берёт свой слот в обход очереди и гасит резерв
    claimed = subprocess.run(
        [sys.executable, str(MODULE), "run", "--kind", "lane",
         "--claim", token, "--", "true"],
        capture_output=True, text=True, timeout=60, env=_lane_env(1),
    )
    assert claimed.returncode == 0, f"rc={claimed.returncode}, stderr={claimed.stderr}"
    assert not list(rdir.glob("*.json")), "claim не погасил резерв"


def test_race_of_two_reserves_at_one_free_slot_yields_one_winner(hw):
    """Гонка двух reserve при одном свободном слоте — ровно один rc 0
    (реальные процессы, сериализация flock'ом слота, не моки)."""
    procs = [
        subprocess.Popen(
            [sys.executable, str(MODULE), "reserve", "--kind", "lane",
             "--ttl", "600", "--owner", f"l{i}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=_lane_env(1),
        )
        for i in (1, 2)
    ]
    outs = [p.communicate(timeout=60) for p in procs]
    rcs = [p.returncode for p in procs]
    assert sorted(rc == 0 for rc in rcs) == [False, True], f"rc={rcs}, out={outs}"
    winner_out = outs[rcs.index(0)][0].strip()
    assert re.fullmatch(r"[0-9a-f]{32}", winner_out)
    rdir = Path(os.environ["HW_PERMIT_DIR"]) / "reservations"
    files = list(rdir.glob("*.json"))
    assert len(files) == 1, "оба резерва легли на один слот"
    assert json.loads(files[0].read_text(encoding="utf-8"))["slot"] == 0


def test_reservation_dies_by_ttl(hw):
    """Истёкший по TTL резерв гаснет сам при первом чтении."""
    rdir = Path(os.environ["HW_PERMIT_DIR"]) / "reservations"
    rdir.mkdir(parents=True)
    token = "a" * 32
    (rdir / f"{token}.json").write_text(json.dumps(
        {"kind": "lane", "owner": "l9", "slot": 0, "pid": os.getpid(),
         "expires": time.time() - 1},
    ), encoding="utf-8")
    assert hw._pinned("lane") == set()
    assert not (rdir / f"{token}.json").exists()


def test_reservation_dies_with_dead_pid(hw):
    """Резерв умершего процесса lane up гаснет сам — слот возвращается пулу."""
    rdir = Path(os.environ["HW_PERMIT_DIR"]) / "reservations"
    rdir.mkdir(parents=True)
    token = "b" * 32
    (rdir / f"{token}.json").write_text(json.dumps(
        {"kind": "lane", "owner": "l9", "slot": 0, "pid": 999999999,
         "expires": time.time() + 600},
    ), encoding="utf-8")
    assert hw._pinned("lane") == set()
    assert not (rdir / f"{token}.json").exists()


def test_release_removes_reservation_idempotently(hw):
    proc = _reserve_cli(1)
    token = proc.stdout.strip()
    first = subprocess.run(
        [sys.executable, str(MODULE), "release", token],
        capture_output=True, text=True, timeout=60,
    )
    assert first.returncode == 0 and "снят" in first.stdout
    assert not list((Path(os.environ["HW_PERMIT_DIR"]) / "reservations").glob("*.json"))
    second = subprocess.run(
        [sys.executable, str(MODULE), "release", token],
        capture_output=True, text=True, timeout=60,
    )
    assert second.returncode == 0 and "нет" in second.stdout


def test_claim_refuses_dead_token_without_running_command(hw):
    """run --claim по мёртвому токену — rc 3 с одной строкой, без traceback."""
    proc = subprocess.run(
        [sys.executable, str(MODULE), "run", "--kind", "lane",
         "--claim", "0" * 32, "--", "true"],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 3, f"rc={proc.returncode}, stderr={proc.stderr}"
    assert "не живой" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_status_shows_reservations_in_text_and_json(hw, capsys):
    """status показывает резервы строкой, status --json — тем же отчёт JSON."""
    proc = _reserve_cli(1)
    token = proc.stdout.strip()
    assert hw.cmd_status() == 0
    text = capsys.readouterr().out
    assert f"резерв: {token}" in text and "l106" in text
    out = subprocess.run(
        [sys.executable, str(MODULE), "status", "--json"],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0
    payload = json.loads(out.stdout)
    reservations = payload["kinds"]["lane"]["reservations"]
    assert len(reservations) == 1
    assert reservations[0]["token"] == token
    assert reservations[0]["owner"] == "l106"


def test_free_slots_skips_pinned_slots(hw):
    """Счёт свободных не считает зажатые резервами слоты (учёт резервов)."""
    token, _ = hw.reserve_slot("lane", "l7", ttl_s=600)
    assert token
    assert hw._pinned("lane") == {0}
    assert hw.free_slots("lane") == 11  # 12 слотов минус зажатый резервом
    assert hw.free_slots("lane", except_index=0) == 11
    hw.release_reservation(token)
    assert hw.free_slots("lane") == 12


# --- Возврат attempt 1: гонки среза резерва и токена ---------------------------


def test_reserve_rechecks_pin_under_the_slot_lock(hw, monkeypatch):
    """P1-1 (reserve/reserve): резерв появился на слоте ПОСЛЕ среза _pinned, но
    до flock — перепроверка под замком бракует слот: второй резерв на slot 0
    не пишется. Детерминированный двойник реального прогона вердикта."""
    monkeypatch.setitem(hw.SLOTS, "lane", 1)
    calls = {"n": 0}

    def racing(kind, except_token=None):
        calls["n"] += 1
        return set() if calls["n"] == 1 else {0}  # к моменту замка резерв уже записан

    monkeypatch.setattr(hw, "_pinned", racing)
    token, refusal = hw.reserve_slot("lane", "l1", ttl_s=600)
    assert token is None and refusal, f"второй резерв прошёл: {token}"
    assert calls["n"] >= 2, "перепроверка под замком не вызывалась"
    rdir = Path(os.environ["HW_PERMIT_DIR"]) / "reservations"
    assert list(rdir.glob("*.json")) == [], "резерв записан на зажатый слот"


def test_acquire_rechecks_pin_under_the_slot_lock(hw, monkeypatch):
    """P1-1 (reserve/tokenless run): pin появился после среза, но до flock —
    tokenless acquire не занимает зарезервированный слот, а ждёт."""
    monkeypatch.setitem(hw.SLOTS, "lane", 1)
    monkeypatch.setattr(hw, "resources", lambda kind=None: dict(
        available_mb=10, load1=0.0, cores=1, mem_ok=True, load_ok=True))
    calls = {"n": 0}

    def racing(kind, except_token=None):
        calls["n"] += 1
        return {0} if calls["n"] >= 2 else set()

    monkeypatch.setattr(hw, "_pinned", racing)
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) >= 2:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        hw.acquire("lane", ["ждущий"], announce=None, sleep=fake_sleep)
    assert len(sleeps) == 2, "слот занят, хотя зажат резервом"
    assert list(Path(os.environ["HW_PERMIT_DIR"]).glob("lane-*.json")) == []


def test_claim_token_released_while_waiting_does_not_take_the_slot(hw, monkeypatch):
    """P1-2: release во время ожидания ресурсов отменяет claim — слот не
    занимается, поднимается ReservationDead (раньше: rc 0 по мёртвому токену)."""
    monkeypatch.setitem(hw.SLOTS, "lane", 1)
    token, _ = hw.reserve_slot("lane", "l1", ttl_s=600)
    assert token
    state = {"n": 0}

    def fake_resources(kind=None):
        state["n"] += 1
        return dict(available_mb=10, load1=0.0, cores=1,
                    mem_ok=state["n"] > 2, load_ok=True)

    monkeypatch.setattr(hw, "resources", fake_resources)

    def fake_sleep(s):
        hw.release_reservation(token)  # lane up отказался, пока панель ждала память

    with pytest.raises(hw.ReservationDead, match="не дожил до занятия слота"):
        hw.acquire("lane", ["панель"], announce=None, sleep=fake_sleep,
                   claim_token=token)
    assert hw._read_holder("lane", 0) is None, "слот занят по мёртвому токену"
    rdir = Path(os.environ["HW_PERMIT_DIR"]) / "reservations"
    assert list(rdir.glob("*.json")) == []


def test_claim_token_expired_while_waiting_does_not_take_the_slot(hw, monkeypatch):
    """P1-2: TTL истёк во время ожидания ресурсов — то же: слот не занимается."""
    monkeypatch.setitem(hw.SLOTS, "lane", 1)
    token, _ = hw.reserve_slot("lane", "l1", ttl_s=600)
    path = Path(os.environ["HW_PERMIT_DIR"]) / "reservations" / f"{token}.json"
    state = {"n": 0}

    def fake_resources(kind=None):
        state["n"] += 1
        return dict(available_mb=10, load1=0.0, cores=1,
                    mem_ok=state["n"] > 2, load_ok=True)

    monkeypatch.setattr(hw, "resources", fake_resources)

    def fake_sleep(s):
        if path.exists():  # purge мог уже погасить истёкший резерв при чтении
            data = json.loads(path.read_text(encoding="utf-8"))
            data["expires"] = time.time() - 1  # TTL истёк, пока ждали память
            path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(hw.ReservationDead):
        hw.acquire("lane", ["панель"], announce=None, sleep=fake_sleep,
                   claim_token=token)
    assert hw._read_holder("lane", 0) is None


def test_second_claim_after_consumed_reservation_refuses(hw, monkeypatch):
    """P1-2: погашенный первым claim'ом резерв не принимает второй claim —
    rc 3, команда не стартует."""
    monkeypatch.setitem(hw.SLOTS, "lane", 2)
    token, _ = hw.reserve_slot("lane", "l1", ttl_s=600)
    assert hw.cmd_run("lane", ["true"], claim_token=token) == 0
    ran = []

    def fake_run(cmd, *a, **k):
        ran.append(cmd)
        return 0

    monkeypatch.setattr(hw.subprocess, "run", fake_run)
    assert hw.cmd_run("lane", ["не-должна-стартовать"], claim_token=token) == 3
    assert ran == []


# --- Возврат attempt 3: мутации резерва под одним замком токена -----------------


def test_refresh_serializes_with_release_no_resurrection(hw, monkeypatch):
    """P1 (возврат attempt 3): release, вклинившийся в окно refresh между
    чтением и записью, выполняется только ПОСЛЕ замка токена — запись refresh
    не воскрешает снятый резерв (замер вердикта: воскресал, claim rc=0)."""
    import threading

    token, _ = hw.reserve_slot("lane", "l1", ttl_s=600)
    release_result = []
    threads = []
    real_write = hw._write_json

    def racing_write(path, data):
        t = threading.Thread(
            target=lambda: release_result.append(hw.release_reservation(token))
        )
        threads.append(t)
        t.start()
        time.sleep(0.2)  # окно: конкурентный release обязан ждать замок токена
        assert release_result == [], "release прошёл внутри чужого замка токена"
        out = real_write(path, data)
        return out  # join снаружи: замок токена освобождается выходом из refresh

    monkeypatch.setattr(hw, "_write_json", racing_write)
    assert hw.refresh_reservation(token, ttl_s=600, kind="lane") is True
    for t in threads:
        t.join(timeout=5)
    assert release_result == [True], "release не выполнился после замка"
    rdir = Path(os.environ["HW_PERMIT_DIR"]) / "reservations"
    assert not list(rdir.glob("*.json")), "токен воскрес после release"


def test_refresh_serializes_with_consume_no_resurrection(hw, monkeypatch):
    """P1 (возврат attempt 3): consume панели в окне refresh lane up —
    погашенный токен не восстанавливается записью продления."""
    import threading

    token, _ = hw.reserve_slot("lane", "l1", ttl_s=600)
    consume_result = []
    threads = []
    real_write = hw._write_json

    def racing_write(path, data):
        t = threading.Thread(
            target=lambda: consume_result.append(hw._consume_reservation(token, "lane"))
        )
        threads.append(t)
        t.start()
        time.sleep(0.2)  # окно: consume обязан ждать замок токена
        assert consume_result == [], "consume прошёл внутри чужого замка токена"
        out = real_write(path, data)
        return out  # join снаружи: замок токена освобождается выходом из refresh

    monkeypatch.setattr(hw, "_write_json", racing_write)
    assert hw.refresh_reservation(token, ttl_s=600, kind="lane") is True
    for t in threads:
        t.join(timeout=5)
    assert consume_result == [True], "consume не выполнился после замка"
    rdir = Path(os.environ["HW_PERMIT_DIR"]) / "reservations"
    assert not list(rdir.glob("*.json")), "токен воскрес после consume"


def test_consumed_token_survives_refresh_and_claim_refuses(hw, monkeypatch):
    """Погашенный токен не продлевается; повторный claim — rc 3 без запуска
    команды (возврат attempt 3: «повторный запуск»)."""
    monkeypatch.setitem(hw.SLOTS, "lane", 2)
    token, _ = hw.reserve_slot("lane", "l1", ttl_s=600)
    assert hw._consume_reservation(token, "lane") is True
    assert hw.refresh_reservation(token, ttl_s=600, kind="lane") is False
    assert hw.refresh_reservation(token, ttl_s=600, kind=None) is False
    rdir = Path(os.environ["HW_PERMIT_DIR"]) / "reservations"
    assert not list(rdir.glob("*.json")), "резерв восстановился"
    ran = []
    monkeypatch.setattr(hw.subprocess, "run", lambda cmd, *a, **k: ran.append(cmd) or 0)
    assert hw.cmd_run("lane", ["не-должна-стартовать"], claim_token=token) == 3
    assert ran == []


# --- Возврат attempt 2: резерв живёт через ожидание памяти (keep-alive) --------


def test_refresh_reservation_extends_live_token_only(hw):
    """Живой резерв продлевается (expires растёт), мёртвый — нет."""
    token, _ = hw.reserve_slot("lane", "l1", ttl_s=600)
    path = Path(os.environ["HW_PERMIT_DIR"]) / "reservations" / f"{token}.json"
    old = json.loads(path.read_text(encoding="utf-8"))["expires"]
    time.sleep(0.05)
    assert hw.refresh_reservation(token, ttl_s=600, kind="lane") is True
    new = json.loads(path.read_text(encoding="utf-8"))["expires"]
    assert new > old, "TTL не продлён"
    assert hw.refresh_reservation(token, ttl_s=600, kind="tests") is False  # чужой вид
    hw.release_reservation(token)
    assert hw.refresh_reservation(token, ttl_s=600, kind="lane") is False  # мёртвый


def test_waiter_rechecks_pin_and_takes_another_slot(hw, monkeypatch):
    """Сценарий треда P1-B (возврат attempt 2): два свободных слота, срез
    waiter'а без пинов, reserve пинит slot 0 до его замка — waiter бракует
    slot 0 ПОД замком и берёт slot 1: claimant не остаётся без слота."""
    monkeypatch.setitem(hw.SLOTS, "lane", 2)
    monkeypatch.setattr(hw, "resources", lambda kind=None: dict(
        available_mb=10, load1=0.0, cores=1, mem_ok=True, load_ok=True))
    calls = {"n": 0}

    def racing(kind, except_token=None):
        calls["n"] += 1
        return {0} if calls["n"] >= 2 else set()

    monkeypatch.setattr(hw, "_pinned", racing)
    fd, index = hw.acquire("lane", ["ждущий"], announce=None)
    try:
        assert index == 1, "waiter обязан взять slot 1, а не зажатый slot 0"
        assert hw._read_holder("lane", 1) is not None
        assert hw._read_holder("lane", 0) is None, "waiter занял зажатый slot 0"
    finally:
        hw.release("lane", index, fd)


def test_acquire_refreshes_claim_token_while_waiting(hw, monkeypatch):
    """P1 (возврат attempt 2): живой claim-токен продлевается в ожидании
    ресурсов — TTL не истекает, пока панель ждёт память."""
    monkeypatch.setitem(hw.SLOTS, "lane", 1)
    token, _ = hw.reserve_slot("lane", "l1", ttl_s=600)
    state = {"n": 0}

    def fake_resources(kind=None):
        state["n"] += 1
        return dict(available_mb=10, load1=0.0, cores=1,
                    mem_ok=state["n"] > 2, load_ok=True)

    monkeypatch.setattr(hw, "resources", fake_resources)
    refreshes = []
    monkeypatch.setattr(
        hw, "refresh_reservation",
        lambda token_, ttl_s=600, kind=None: refreshes.append(token_) or True,
    )
    fd, index = hw.acquire("lane", ["панель"], announce=None,
                           claim_token=token, refresh_s=0)
    try:
        assert fd is not None
        assert refreshes == [token, token], "продление не шло в раундах ожидания"
    finally:
        hw.release("lane", index, fd)


def test_cleanup_cannot_reuse_slot_while_refresh_holds_the_lock(hw, monkeypatch):
    """P1 (возврат attempt 4): TTL записи истёк, пока refresh держит замок
    токена и готовит запись. Очистка (внутри _pinned) не смеет удалить
    запись в этом окне: второй reserve НЕ получает slot 0, после refresh
    жив ровно один резерв (замер вердикта: slots=[0, 0])."""
    import threading

    monkeypatch.setitem(hw.SLOTS, "lane", 1)
    token, _ = hw.reserve_slot("lane", "l1", ttl_s=600)
    path = Path(os.environ["HW_PERMIT_DIR"]) / "reservations" / f"{token}.json"
    second = {}
    real_write = hw._write_json

    def racing_write(p, data):
        # ход времени: запись истекает, пока refresh держит замок токена
        d = json.loads(path.read_text(encoding="utf-8"))
        d["expires"] = time.time() - 1
        path.write_text(json.dumps(d), encoding="utf-8")
        t = threading.Thread(
            target=lambda: second.update(
                res=hw.reserve_slot("lane", "l2", ttl_s=600)
            )
        )
        t.start()
        t.join(timeout=15)
        out = real_write(p, data)  # refresh дописывает продлённую запись
        return out

    monkeypatch.setattr(hw, "_write_json", racing_write)
    assert hw.refresh_reservation(token, ttl_s=600, kind="lane") is True
    assert second.get("res", (None, None))[0] is None, (
        f"второй reserve переиспользовал слот: {second}"
    )
    rdir = Path(os.environ["HW_PERMIT_DIR"]) / "reservations"
    files = sorted(p.name for p in rdir.glob("*.json"))
    assert files == [f"{token}.json"], f"ожидался ровно один резерв, лежит {files}"


def test_cleanup_purges_unlocked_dead_reservation_under_token_lock(hw):
    """Очистка в общем протоколе: мёртвая запись без активной мутации
    удаляется под NB-замком токена с перечиткой; слот освобождается."""
    monkey_free = None
    token, _ = hw.reserve_slot("lane", "l1", ttl_s=600)
    path = Path(os.environ["HW_PERMIT_DIR"]) / "reservations" / f"{token}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["expires"] = time.time() - 1  # TTL истёк, мутаций нет
    path.write_text(json.dumps(data), encoding="utf-8")
    assert hw._pinned("lane") == set()
    assert not path.exists(), "мёртвая запись не убрана под замком токена"
    assert hw.free_slots("lane") == 12


def test_status_shows_effective_ci_job_capacity(hw, capsys):
    """status: job CI/run_tests берёт любой свободный слот tests (3 из 3 свободны), лимит на репозиторий."""
    assert hw.cmd_status() == 0
    out = capsys.readouterr().out
    assert "для CI/run_tests доступно слотов: 3 из 3 (любой свободный; лимит репозитория: 2)" in out
    assert hw.cmd_status(json_output=True) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["kinds"]["tests"]["ci_job_slots"] == 3
    assert data["kinds"]["lane"]["ci_job_slots"] is None


# --- Панель, закрытая после вердикта, освобождает слот review -----------------


def test_closed_review_panel_frees_slot_for_reraised_panel(hw):
    """Панель закрыта после вердикта (процесс ушёл) — её слот берёт перевыпущенная
    панель; пока все шесть review заняты, новая панель ждёт и не проходит."""
    held = [hw.acquire("review", ["панель проверяющего"], announce=None)
            for _ in range(hw.SLOTS["review"])]
    try:
        with pytest.raises(hw.PermitTimeout):
            hw.acquire("review", ["перевыпуск панели"], announce=None, timeout_s=1)
        fd, index = held.pop(0)
        hw.release("review", index, fd)  # панель закрыта после вердикта
        fd2, index2 = hw.acquire("review", ["перевыпуск панели"], announce=None, timeout_s=5)
        assert index2 is not None
        hw.release("review", index2, fd2)
    finally:
        for fd, index in held:
            hw.release("review", index, fd)
