"""Наряд mem-reaper: запас родителя (п.2), нагрузка только для tests (п.10),
режим проверяющего без слота (п.11) и PDEATHSIG у ребёнка-держателя (RC5, п.9).

Все проверки идут на подложном HW_PERMIT_DIR и подложной cgroup-иерархии.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from orchestration.hw_permit import WORKER_UNIT

WORKER_SERVICE = WORKER_UNIT.rsplit("/", 1)[-1]

REPO = Path(__file__).resolve().parents[2]
MODULE = REPO / "orchestration" / "hw_permit.py"

PDEATHSIG_CHILD = (
    "import ctypes, importlib.util, os, signal, time\n"
    "libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
    "libc.prctl(1, signal.SIGKILL)\n"  # PR_SET_PDEATHSIG
    "if os.getppid() == 1:\n"
    "    os._exit(9)  # родитель умер до установки prctl — не сиротеем\n"
    f"spec = importlib.util.spec_from_file_location('h', {str(MODULE)!r})\n"
    "m = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(m)\n"
    "m._host_mem_full_psi = lambda: 40.0\n"  # Exercise CI serialization under pressure.
    "fd, i = m.acquire('tests', ['ребёнок'], announce=None)\n"
    "os.kill(os.getpid(), signal.SIGSTOP)\n"
    "m.release('tests', i, fd)\n"
)


def _load():
    spec = importlib.util.spec_from_file_location("hw_permit_mem_reaper", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def hw(tmp_path, monkeypatch):
    # Воркер наряда mem-reaper: гейт гоняется под `hw-permit run`, который
    # ставит детям HW_PERMIT_HELD — быстрый путь повторного входа не должен
    # действовать внутри юнит-тестов модуля.
    # Synthetic holders must not inherit the runner's shared CI identity.
    # _waiter sets the intended priority explicitly for each contender.
    for key in ("HW_PERMIT_HELD", "HW_PERMIT_PRIORITY", "GITHUB_ACTIONS",
                "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT",
                "HW_PERMIT_RESERVE_MB", "HW_PERMIT_URGENT_RESERVE_MB"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    # Подложная иерархия: служба с потолком 16 ГБ и текущим 1 ГБ (запас 14648 МБ).
    service = tmp_path / "sysfs" / "system.slice" / WORKER_SERVICE
    service.mkdir(parents=True, exist_ok=True)
    (service / "memory.high").write_text("max\n")
    for name, value in (("high", "max"), ("max", "max"), ("current", "0")):
        (service.parent / f"memory.{name}").write_text(value)
    (service / "memory.max").write_text(f"{20 * 1024**3}\n", encoding="utf-8")
    (service / "memory.current").write_text(f"{5 * 1024**3}\n", encoding="utf-8")
    proc = tmp_path / "proc-self-cgroup"
    proc.write_text(f"0::/system.slice/{WORKER_SERVICE}\n", encoding="utf-8")
    monkeypatch.setenv("HW_PERMIT_CGROUP_ROOT", str(tmp_path / "sysfs"))
    monkeypatch.setenv("HW_PERMIT_PROC_CGROUP", str(proc))
    monkeypatch.setenv("HW_PERMIT_MIN_MEM_MB", "1")
    monkeypatch.setenv("HW_PERMIT_MAX_LOAD_PER_CORE", "10000")
    monkeypatch.setattr(Path, "read_text", Path.read_text)  # ничего не мутим
    return _load()


def _res(available=8000, load1=1.0, cores=8, parent_head=None,
         mem_ok=True, load_ok=True) -> dict:
    return {"available_mb": available, "load1": load1, "cores": cores,
            "parent_head_mb": parent_head, "mem_ok": mem_ok, "load_ok": load_ok}


# --- п.2: mem_ok учитывает запас родителя --------------------------------------


def test_parent_head_mb_computed_from_cgroup(hw):
    mod = hw
    # cgroup v2 считает в байтах: (20−5) ГиБ = 15360 МБ
    assert mod._parent_head_mb() == 15360


def test_mem_ok_false_when_parent_head_is_small(hw, monkeypatch):
    monkeypatch.setattr(hw, "_meminfo_fields", lambda *a, **k: {"MemAvailable": 8_000_000})
    monkeypatch.setattr(hw, "MIN_AVAILABLE_MB", 16000)  # 15360 < 16000
    res = hw.resources()
    assert res["parent_head_mb"] == 15360
    assert res["mem_ok"] is False, "хост полон, но родитель на упоре — старт ждёт"


def test_mem_ok_true_when_parent_head_is_big(hw, monkeypatch):
    monkeypatch.setattr(hw, "_meminfo_fields", lambda *a, **k: {"MemAvailable": 20_000_000})
    monkeypatch.setattr(hw, "MIN_AVAILABLE_MB", 15000)
    assert hw.resources()["mem_ok"] is True


def test_mem_ok_unknown_without_service_files(hw, monkeypatch):
    """Missing service facts must not grant new heavy admission."""
    hw.CGROUP_ROOT.joinpath  # exists check only
    (hw.CGROUP_ROOT / "system.slice" / WORKER_SERVICE / "memory.max").unlink()
    monkeypatch.setattr(hw, "_meminfo_fields", lambda *a, **k: {"MemAvailable": 8_000_000})
    res = hw.resources()
    assert res["parent_head_mb"] is None
    assert res["mem_ok"] is False
    assert "memory.max" in res["memory_unknown"]


def test_acquire_waits_while_parent_head_is_small(hw, monkeypatch):
    monkeypatch.setattr(hw, "resources",
                        lambda kind=None: _res(parent_head=100, mem_ok=False))
    sleeps = []

    def capped_sleep(_):
        sleeps.append(1)
        if len(sleeps) >= 3:
            raise StopIteration  # приобрели бы ждущий цикл — обрываем

    monkeypatch.setattr(hw.time, "sleep", capped_sleep)
    with pytest.raises(StopIteration):
        hw.acquire("tests", ["никогда"], announce=None)
    assert len(sleeps) == 3, "acquire должен ждать, а не стартовать"


# --- п.10: load_ok решает только для tests -------------------------------------


@pytest.mark.parametrize("kind", ["lane", "review"])
def test_load_gate_blocks_tests_but_not_panels(hw, monkeypatch, kind):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("HW_PERMIT_PRIORITY", raising=False)
    state = {"n": 0}

    def resources(kind=None):
        state["n"] += 1
        res = _res(load1=30.0, cores=8, load_ok=False)
        if state["n"] > 2:
            res["load_ok"] = True
        return res

    monkeypatch.setattr(hw, "resources", resources)

    def capped_sleep(_):
        assert state["n"] <= 3, "tests должен был дождаться падения нагрузки"

    monkeypatch.setattr(hw.time, "sleep", capped_sleep)
    fd, index = hw.acquire("tests", ["тяжёлый pytest"])
    assert state["n"] > 2, "tests обязан ждать падения нагрузки"
    hw.release("tests", index, fd)

    # Panels bypass even the CI ceiling; memory and slots still gate admission.
    monkeypatch.setattr(hw, "resources", lambda kind=None: _res(load1=49.0, load_ok=False))
    monkeypatch.setattr(hw.time, "sleep",
                        lambda s: (_ for _ in ()).throw(AssertionError(f"{kind} waited for load")))
    fd, index = hw.acquire(kind, ["панель"])
    assert fd is not None
    hw.release(kind, index, fd)


# --- п.11: режим без слота (панель проверяющего) -------------------------------


def test_no_slot_runs_without_taking_a_slot(hw, monkeypatch):
    monkeypatch.setattr(hw, "_meminfo_fields", lambda *a, **k: {"MemAvailable": 8_000_000})
    slots = Path(os.environ["HW_PERMIT_DIR"])
    slots.mkdir(parents=True, exist_ok=True)
    assert hw.cmd_run("lane", ["true"], take_slot=False) == 0
    assert list(slots.glob("lane-*.json")) == []
    assert list(slots.glob("lane-*.lock")) == []
    assert list(slots.glob("lane.waiters/*")) == []


def test_no_slot_waits_when_memory_is_short(hw, monkeypatch):
    """Проверяющий без слота всё равно ждёт mem_ok (тред #134)."""
    calls = {"n": 0}

    def resources(kind=None):
        calls["n"] += 1
        if calls["n"] > 2:  # память освободилась
            return _res(parent_head=20000_000)
        return _res(parent_head=100, mem_ok=False)

    monkeypatch.setattr(hw, "resources", resources)
    monkeypatch.setattr(hw.time, "sleep", lambda s: None)
    fd, index = hw.acquire("lane", ["проверка"], take_slot=False)
    assert calls["n"] > 2, "проверяющий обязан был ждать память"
    assert fd is None and index is None


def test_cli_no_slot_flag(hw, monkeypatch):
    monkeypatch.setattr(hw, "_meminfo_fields", lambda *a, **k: {"MemAvailable": 8_000_000})
    assert hw.main(["run", "--kind", "lane", "--no-slot", "--", "true"]) == 0


# --- RC5 (п.9): ребёнок-держатель не сиротеет ----------------------------------


def _holder_process() -> subprocess.Popen:
    """Родитель + ребёнок с PDEATHSIG; родитель печатает pid ребёнка."""
    code = (
        "import os, signal, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', {PDEATHSIG_CHILD!r}], stdout=subprocess.DEVNULL)\n"
        # Slot creation precedes SIGSTOP. Announce readiness only after the kernel reports the stop.
        "pid, status = os.waitpid(p.pid, os.WUNTRACED)\n"
        "if not os.WIFSTOPPED(status) or os.WSTOPSIG(status) != signal.SIGSTOP:\n"
        "    sys.exit('holder child did not stop')\n"
        "os.write(1, (str(pid) + chr(10)).encode('ascii'))\n"
        "time.sleep(300)\n"
    )
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)


def _wait_holder_file(index: int, timeout: float = 10.0) -> Path:
    slot = Path(os.environ["HW_PERMIT_DIR"]) / f"tests-{index}.json"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if slot.exists():
            return slot
        time.sleep(0.05)
    pytest.fail("ребёнок не занял слот")


def _holder_gone(index: int, timeout: float = 5.0) -> bool:
    slot = Path(os.environ["HW_PERMIT_DIR"]) / f"tests-{index}.json"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not slot.exists():
            return True
        time.sleep(0.05)
    return False


def _child_pid_of(holder: subprocess.Popen) -> int:
    poller = select.poll()
    poller.register(holder.stdout, select.POLLIN)
    assert poller.poll(10_000), "Timed out waiting for the holder child to stop"
    line = os.read(holder.stdout.fileno(), 64)
    assert line.endswith(b"\n") and line[:-1].isdigit(), "Holder failed to report a stopped child"
    return int(line)


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def test_child_dies_when_holder_is_killed(hw):
    """RC5: авария родителя до SIGCONT — ребёнок гибнет, слот освобождается."""
    holder = _holder_process()
    try:
        child = _child_pid_of(holder)
        _wait_holder_file(0)
        os.kill(holder.pid, signal.SIGKILL)  # авария родителя
        _kill(holder)
        deadline = time.monotonic() + 5
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except OSError:
                alive = False
                break
            time.sleep(0.05)
        assert not alive, "ребёнок сиротеет: пережил смерть родителя без prctl"
        # мёртвая запись держателя чистится при первом же чтении
        assert hw._read_holder("tests", 0) is None
        assert _holder_gone(0), "слот не освободился после гибели ребёнка"
    finally:
        _kill(holder)


def test_healthy_holder_child_releases_after_sigcont(hw):
    """Штатный путь: родитель жив — ребёнок сам release() после SIGCONT."""
    holder = _holder_process()
    try:
        child = _child_pid_of(holder)
        _wait_holder_file(0)
        os.kill(child, signal.SIGCONT)
        assert _holder_gone(0), "ребёнок не отпустил слот после SIGCONT"
    finally:
        _kill(holder)


# --- п.13: CI-ждущий встаёт в очереди впереди локальных -------------------------


HOLD_THEN_STOP = (
    "import importlib.util, os, signal, sys, time\n"
    f"spec = importlib.util.spec_from_file_location('h', {str(MODULE)!r})\n"
    "m = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(m)\n"
    "m._host_mem_full_psi = lambda: 40.0\n"  # Exercise CI serialization under pressure.
    "fd, i = m.acquire('tests', ['ждущий'], announce=None)\n"
    "print('hold', flush=True)\n"
    "os.kill(os.getpid(), signal.SIGSTOP)\n"
    "m.release('tests', i, fd)\n"
)


def _waiter(ci: bool, ready_flag: Path) -> subprocess.Popen:
    """Приоритет ждущего задаётся явно: на раннере GitHub GITHUB_ACTIONS=true
    наследуется всем детям, поэтому «локального» надо очищать от признака —
    иначе п.13 в CI не проверяется (вернувшийся красный canon 42562f2)."""
    env = dict(os.environ)
    if ci:
        env["HW_PERMIT_PRIORITY"] = "ci"
    else:
        env.pop("GITHUB_ACTIONS", None)
        env["HW_PERMIT_PRIORITY"] = "local"
    return subprocess.Popen(
        [sys.executable, "-c", HOLD_THEN_STOP],
        env=env, stdout=subprocess.PIPE,
    )


def _holder_slots() -> dict[int, int]:
    slots = Path(os.environ["HW_PERMIT_DIR"])
    out = {}
    for path in slots.glob("tests-*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        index = int(path.stem.split("-")[1])
        out[index] = int(data.get("pid", 0))
    return out


def _wait_until(pred, timeout: float = 15.0, step: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return False


def test_ci_waiter_jumps_ahead_of_earlier_local_waiter(hw):
    """п.13: локальный ждущий встал раньше, но CI получает освободившийся
    слот первым; локальный дожидается следующего."""
    h0 = _holder_process()  # занимает слот 0 (как _holder_process из RC5)
    try:
        child0 = _child_pid_of(h0)
        _wait_holder_file(0)
        h1 = _holder_process()
        try:
            child1 = _child_pid_of(h1)
            _wait_holder_file(1)
            # п.14: слотов tests три — третий держатель закрывает слот 2
            h2 = _holder_process()
            try:
                _child_pid_of(h2)
                _wait_holder_file(2)
                local = _waiter(ci=False, ready_flag=Path("/dev/null"))
                ci = _waiter(ci=True, ready_flag=Path("/dev/null"))
                try:
                    time.sleep(3)  # оба в очереди, слоты заняты
                    slots = _holder_slots()
                    assert set(slots) == {0, 1, 2}
                    # освобождаем слот 0: очередь решает CI
                    os.kill(h0.pid, signal.SIGKILL)
                    h0.wait()
                    ok = _wait_until(lambda: ci.pid in _holder_slots().values())
                    assert ok, "CI-ждущий не получил слот впереди локального"
                    assert local.pid not in _holder_slots().values(), \
                        "локальный не должен был обойти CI"
                    # следующий слот — локальному
                    os.kill(h1.pid, signal.SIGKILL)
                    h1.wait()
                    assert _wait_until(lambda: local.pid in _holder_slots().values()), \
                        "локальный ждущий не получил следующий слот"
                finally:
                    for proc in (local, ci):
                        if proc.poll() is None:
                            proc.kill()
                        proc.wait()
            finally:
                if h2.poll() is None:
                    h2.kill()
                h2.wait()
        finally:
            if h1.poll() is None:
                h1.kill()
            h1.wait()
    finally:
        if h0.poll() is None:
            h0.kill()
        h0.wait()


def test_local_waiter_takes_slot_when_no_ci_waiting(hw):
    """Без CI-ждущих порядок прежний: освободившийся слот берёт локальный."""
    h0 = _holder_process()
    try:
        _child_pid_of(h0)
        _wait_holder_file(0)
        local = _waiter(ci=False, ready_flag=Path("/dev/null"))
        try:
            time.sleep(2)
            os.kill(h0.pid, signal.SIGKILL)
            h0.wait()
            assert _wait_until(lambda: local.pid in _holder_slots().values()), \
                "без CI очередь не должна никого задерживать"
        finally:
            if local.poll() is None:
                local.kill()
            local.wait()
    finally:
        if h0.poll() is None:
            h0.kill()
        h0.wait()


def test_my_priority_from_env(hw, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("HW_PERMIT_PRIORITY", raising=False)
    assert hw._my_priority() == "local"
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "ci")
    assert hw._my_priority() == "ci"
    monkeypatch.delenv("HW_PERMIT_PRIORITY")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert hw._my_priority() == "ci"


def test_default_slots_tests_is_three(hw):
    """п.14 (владелец): умолчание слотов tests = 3; fixture не задаёт env.

    Контрольная мутация п.14: откат умолчания к "2" — тест краснеет.
    """
    assert hw.SLOTS["tests"] == 3


def test_no_slot_timeout_raises_permit_timeout(hw, monkeypatch):
    """Наряд svyaz-board-automerge: режим проверяющего (take_slot=False) тоже
    умеет конечное ожидание — память не появляется за timeout_s → PermitTimeout
    с видом kind и числом секунд, а не бесконечное молчание."""
    monkeypatch.setattr(hw, "resources", lambda kind=None: _res(parent_head=100, mem_ok=False))
    monkeypatch.setattr(hw.time, "sleep", lambda s: None)
    with pytest.raises(hw.PermitTimeout) as excinfo:
        hw.acquire("lane", ["проверка"], take_slot=False, timeout_s=5)
    message = str(excinfo.value)
    assert "lane" in message and "ждали" in message
    assert "никто (ждём ресурсы)" in message  # держателей нет — ждём именно память


# --- 07.10: CI-приоритет сквозь load-гейт --------------------------------------


@pytest.mark.parametrize("load1", [30.0, 48.0])
def test_ci_priority_gets_higher_load_ceiling(hw, monkeypatch, load1):
    """(+/−) дневная волна полос (load 30–57 при потолке 2×ядер) топила
    обязательный CI часами (три стоячих прогона 07.10). CI-ждущий проходит
    при отдельном потолке 6×ядер; выше потолка и без памяти — ждёт как все."""
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "ci")
    monkeypatch.setattr(hw, "resources", lambda kind=None: _res(load1=load1, cores=8, load_ok=False))
    monkeypatch.setattr(hw.time, "sleep",
                        lambda s: (_ for _ in ()).throw(AssertionError("CI не ждёт load 30")))
    fd, index = hw.acquire("tests", ["pytest CI"])
    assert fd is not None
    hw.release("tests", index, fd)

    state = {"n": 0}

    def cooling(kind=None):
        state["n"] += 1
        res = _res(load1=49.0, cores=8, load_ok=False)
        if state["n"] > 2:
            res["load_ok"] = True
        return res

    monkeypatch.setattr(hw, "resources", cooling)
    monkeypatch.setattr(hw.time, "sleep", lambda s: None)
    fd, index = hw.acquire("tests", ["pytest CI"])
    assert state["n"] > 2, "выше CI-потолка (49 > 6×8) — обязан ждать"
    hw.release("tests", index, fd)

    monkeypatch.setattr(hw, "resources",
                        lambda kind=None: _res(load1=30.0, cores=8, load_ok=False, mem_ok=False))
    with pytest.raises(hw.PermitTimeout):
        hw.acquire("tests", ["pytest CI"], timeout_s=0.5)


# --- permit-cpu-psi: PSI cpu илика-worker гейтит допуск -------------------------


def _write_cpu_pressure(hw, body: str) -> None:
    service = hw.CGROUP_ROOT / "system.slice" / WORKER_SERVICE
    (service / "cpu.pressure").write_text(body, encoding="utf-8")


PSI_BODY = (
    "some avg10=25.00 avg60=25.00 avg300=25.00 total=0\n"
    "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
)


def test_cpu_psi_read_from_fake_cgroup(hw):
    """cpu_psi берётся из some avg60 подложного worker cgroup."""
    _write_cpu_pressure(hw, PSI_BODY)
    res = hw.resources()
    assert res["cpu_psi"] == 25.0
    assert res["cpu_ok"] is False, "25 > 15 — допуск должен ждать голода CPU"


def test_cpu_psi_fail_open(hw):
    """Файла нет или он не разбирается — cpu_ok True (как память, fail-open)."""
    res = hw.resources()
    assert res["cpu_psi"] is None and res["cpu_ok"] is True  # файла нет
    _write_cpu_pressure(hw, "не PSI-формат вообще\n")
    res = hw.resources()
    assert res["cpu_psi"] is None and res["cpu_ok"] is True  # не разбирается


def test_psi_blocks_lane_and_names_reason(hw, monkeypatch):
    """avg60=25 → полоса ждёт (не стартует), причина называет cpu psi."""
    _write_cpu_pressure(hw, PSI_BODY)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("HW_PERMIT_PRIORITY", raising=False)
    announce = io.StringIO()
    monkeypatch.setattr(hw, "ANNOUNCE_SEC", 0.0)  # причина — в первом же раунде
    sleeps = []

    def capped_sleep(_):
        sleeps.append(1)
        if len(sleeps) >= 2:
            raise StopIteration

    monkeypatch.setattr(hw.time, "sleep", capped_sleep)
    with pytest.raises(StopIteration):
        hw.acquire("lane", ["новая полоса"], announce=announce)
    assert len(sleeps) >= 1, "полоса обязана ждать PSI выше порога"
    text = announce.getvalue()
    assert hw.WAIT_LINE_RE.search(text), text
    assert "cpu psi 25 > 15" in text, text


def test_psi_admits_when_quiet(hw, monkeypatch):
    """avg60=5 (тихо) — полоса допускается обычным порядком."""
    _write_cpu_pressure(
        hw,
        "some avg10=5.00 avg60=5.00 avg300=5.00 total=0\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
    )
    monkeypatch.setattr(hw.time, "sleep",
                        lambda s: (_ for _ in ()).throw(AssertionError("полоса ждала тихий PSI")))
    fd, index = hw.acquire("lane", ["новая полоса"])
    assert fd is not None
    hw.release("lane", index, fd)


def test_psi_fallback_service_dir_from_app_slice_scope(hw, monkeypatch):
    """P1 (тред codex): панель в app.slice/example-daemon-*.scope — в её
    /proc/self/cgroup нет службы; канонический каталог
    the system service directory exists → гейт PSI работает."""
    hw.PROC_CGROUP.write_text(
        "0::/app.slice/example-daemon-9f2.scope/lane-x-1\n", encoding="utf-8")
    _write_cpu_pressure(hw, PSI_BODY)
    assert hw._worker_service_dir() == (
        hw.CGROUP_ROOT / "system.slice" / WORKER_SERVICE)
    res = hw.resources()
    assert res["cpu_psi"] == 25.0 and res["cpu_ok"] is False

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("HW_PERMIT_PRIORITY", raising=False)
    sleeps = []

    def capped_sleep(_):
        sleeps.append(1)
        if len(sleeps) >= 2:
            raise StopIteration

    monkeypatch.setattr(hw.time, "sleep", capped_sleep)
    with pytest.raises(StopIteration):
        hw.acquire("lane", ["полоса из scope"], announce=None)
    assert sleeps, "полоса из app.slice scope обязана ждать PSI"


def test_psi_fallback_absent_service_fail_open(hw):
    """Службы нет ни в /proc/self/cgroup, ни в подложном корне — fail-open."""
    hw.PROC_CGROUP.write_text(
        "0::/app.slice/example-daemon-9f2.scope/lane-x-1\n", encoding="utf-8")
    service = hw.CGROUP_ROOT / "system.slice" / WORKER_SERVICE
    for name in ("memory.high", "memory.max", "memory.current"):
        (service / name).unlink()
    service.rmdir()
    assert hw._worker_service_dir() is None
    res = hw.resources()
    assert res["cpu_psi"] is None and res["cpu_ok"] is True
    assert res["parent_head_mb"] is None and res["mem_ok"] is False
    assert "membership" in res["memory_unknown"]


def test_psi_does_not_gate_ci(hw, monkeypatch):
    """CI-ждущий (CI_MAX_LOAD_PER_CORE путь) от PSI не зависит: avg60=25 — допущен."""
    _write_cpu_pressure(hw, PSI_BODY)
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "ci")
    monkeypatch.setattr(hw.time, "sleep",
                        lambda s: (_ for _ in ()).throw(AssertionError("CI не должен ждать PSI")))
    fd, index = hw.acquire("tests", ["pytest CI"])
    assert fd is not None
    hw.release("tests", index, fd)


PSI_20_BODY = (
    "some avg10=20.00 avg60=20.00 avg300=20.00 total=0\n"
    "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
)


def _local_no_ci(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("HW_PERMIT_PRIORITY", raising=False)


def _capped_sleep():
    sleeps = []

    def capped(_):
        sleeps.append(1)
        if len(sleeps) >= 2:
            raise StopIteration

    return sleeps, capped


# --- 11.11: отдельный порог PSI cpu для вида tests -------------------------------


def test_psi_tests_admitted_at_20_lane_waits(hw, monkeypatch):
    """11.11 (решение владельца): tests допускается при avg60=20 (порог 25),
    lane при том же давлении ждёт с причиной общего порога 15."""
    _write_cpu_pressure(hw, PSI_20_BODY)
    _local_no_ci(monkeypatch)
    monkeypatch.setattr(hw.time, "sleep",
                        lambda s: (_ for _ in ()).throw(AssertionError("tests ждал avg60=20 <= 25")))
    fd, index = hw.acquire("tests", ["pytest локальный"])
    assert fd is not None
    hw.release("tests", index, fd)

    announce = io.StringIO()
    monkeypatch.setattr(hw, "ANNOUNCE_SEC", 0.0)
    sleeps, capped = _capped_sleep()
    monkeypatch.setattr(hw.time, "sleep", capped)
    with pytest.raises(StopIteration):
        hw.acquire("lane", ["новая полоса"], announce=announce)
    assert sleeps, "lane обязан ждать avg60=20 > 15"
    text = announce.getvalue()
    assert hw.WAIT_LINE_RE.search(text), text
    assert "cpu psi 20 > 15" in text, text


def test_psi_tests_waits_at_30_names_own_threshold(hw, monkeypatch):
    """avg60=30 > 25 — tests ждёт, причина называет порог именно вида tests."""
    _write_cpu_pressure(
        hw,
        "some avg10=30.00 avg60=30.00 avg300=30.00 total=0\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
    )
    _local_no_ci(monkeypatch)
    announce = io.StringIO()
    monkeypatch.setattr(hw, "ANNOUNCE_SEC", 0.0)
    sleeps, capped = _capped_sleep()
    monkeypatch.setattr(hw.time, "sleep", capped)
    with pytest.raises(StopIteration):
        hw.acquire("tests", ["pytest локальный"], announce=announce)
    assert sleeps, "tests обязан ждать avg60=30 > 25"
    text = announce.getvalue()
    assert hw.WAIT_LINE_RE.search(text), text
    assert "cpu psi 30 > 25" in text, text


def test_psi_tests_boundary_25_admitted(hw, monkeypatch):
    """Граница: avg60=25 для tests допускается — сравнение нестрогое (<=)."""
    _write_cpu_pressure(hw, PSI_BODY)  # avg60=25
    _local_no_ci(monkeypatch)
    monkeypatch.setattr(hw.time, "sleep",
                        lambda s: (_ for _ in ()).throw(AssertionError("tests ждал границу 25 <= 25")))
    fd, index = hw.acquire("tests", ["pytest локальный"])
    assert fd is not None
    hw.release("tests", index, fd)


def test_psi_tests_threshold_env_override(hw, monkeypatch):
    """HW_PERMIT_TESTS_MAX_CPU_PSI переопределяет порог вида tests: env читается
    при загрузке модуля, поэтому проверка — перезагрузка тем же способом, что в
    фикстуре hw, с настоящей переменной окружения, а не подмена атрибута."""
    _write_cpu_pressure(hw, PSI_20_BODY)
    _local_no_ci(monkeypatch)
    monkeypatch.setenv("HW_PERMIT_TESTS_MAX_CPU_PSI", "10")
    mod = _load()
    announce = io.StringIO()
    monkeypatch.setattr(mod, "ANNOUNCE_SEC", 0.0)
    sleeps, capped = _capped_sleep()
    monkeypatch.setattr(mod.time, "sleep", capped)
    with pytest.raises(StopIteration):
        mod.acquire("tests", ["pytest локальный"], announce=announce)
    assert sleeps, "tests обязан ждать avg60=20 > 10"
    text = announce.getvalue()
    assert mod.WAIT_LINE_RE.search(text), text
    assert "cpu psi 20 > 10" in text, text

    monkeypatch.setenv("HW_PERMIT_TESTS_MAX_CPU_PSI", "30")
    relaxed = _load()
    monkeypatch.setattr(relaxed.time, "sleep",
                        lambda s: (_ for _ in ()).throw(AssertionError("tests ждал avg60=20 <= 30")))
    fd, index = relaxed.acquire("tests", ["pytest локальный"])
    assert fd is not None
    relaxed.release("tests", index, fd)


def test_status_json_cpu_ok_per_kind(hw, monkeypatch, capsys):
    """Круг 2 (Codex): status --json показывает cpu_ok каждого вида по его
    порогу — при avg60=20 tests (порог 25) допускается, lane и review (общий
    15) — нет; диагноз не противоречит пуску tests."""
    _write_cpu_pressure(hw, PSI_20_BODY)
    _local_no_ci(monkeypatch)
    assert hw.cmd_status(json_output=True) == 0
    report = json.loads(capsys.readouterr().out)
    kinds = report["kinds"]
    assert kinds["tests"]["cpu_ok"] is True
    assert kinds["lane"]["cpu_ok"] is False
    assert kinds["review"]["cpu_ok"] is False
