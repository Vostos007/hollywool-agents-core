"""Аудит П7: hw_permit пишет ожидание слота в waits.jsonl рядом со своими файлами.

Строка {ts, kind, job_id, repo, waited_s, granted} дописывается после выдачи слота
и при отказе по таймауту; job_id берётся из HW_RUN_JOB_ID (чужой формат — null),
repo — короткое имя репозитория, без путей (возврат 1 Codex). Журнал — наблюдение:
не задерживает выдачу (неблокирующее открытие, вне замка допуска) и не ломает её
(FIFO, симлинк, чужой тип/режим/uid — записи нет, наружу ничего не выходит).
"""

import fcntl
import importlib.util
import json
import os
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
MODULE = REPO / "orchestration" / "hw_permit.py"


def _load():
    spec = importlib.util.spec_from_file_location("hw_permit_waits_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def hw(tmp_path, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    monkeypatch.delenv("HW_RUN_JOB_ID", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("HW_PERMIT_HELD", raising=False)
    monkeypatch.setenv("HW_PERMIT_SLOTS_TESTS", "3")
    monkeypatch.setenv("HW_PERMIT_SLOTS_LANES", "12")
    monkeypatch.setenv("HW_PERMIT_SLOTS_REVIEW", "6")
    monkeypatch.setenv("HW_PERMIT_MIN_MEM_MB", "1")
    monkeypatch.setenv("HW_PERMIT_MAX_LOAD_PER_CORE", "10000")
    # машина может быть под нагрузкой других агентов: пороги PSI не должны решать исход теста
    monkeypatch.setenv("HW_PERMIT_MAX_CPU_PSI", "10000")
    monkeypatch.setenv("HW_PERMIT_TESTS_MAX_CPU_PSI", "10000")
    return _load()


def waits_path() -> Path:
    return Path(os.environ["HW_PERMIT_DIR"]) / "waits.jsonl"


def read_waits() -> list[dict]:
    return [json.loads(line) for line in waits_path().read_text(encoding="utf-8").splitlines()]


def wait_rows(count: int, timeout_s: float = 5.0) -> list[dict]:
    """Строки журнала с ожиданием записи из потока-демона (возврат 2: строка может
    появиться сразу ПОСЛЕ возврата acquire — тест ждёт факт, не мгновенность)."""
    deadline = time.monotonic() + timeout_s
    rows: list[dict] = []
    while time.monotonic() < deadline:
        if waits_path().exists():
            rows = read_waits()
            if len(rows) >= count:
                return rows
        time.sleep(0.01)
    return rows


def test_grant_writes_row_with_job_and_repo(hw, monkeypatch):
    monkeypatch.setenv("HW_RUN_JOB_ID", "job-20261123T120000-abc123")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    fd, index = hw.acquire("lane", ["истинная работа"], announce=None)
    hw.release("lane", index, fd)
    rows = wait_rows(1)
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "lane"
    assert row["granted"] is True
    assert row["job_id"] == "job-20261123T120000-abc123"
    assert row["repo"] == "repo"  # короткое имя, не owner/repo (возврат 1)
    assert isinstance(row["waited_s"], int) and row["waited_s"] >= 0
    time.strptime(row["ts"], "%Y-%m-%dT%H:%M:%S%z")
    assert stat.S_IMODE(waits_path().stat().st_mode) == 0o600
    assert "истинная работа" not in waits_path().read_text(encoding="utf-8")  # без команд


def test_grant_without_env_gives_nulls(hw):
    fd, index = hw.acquire("lane", ["работа"], announce=None)
    hw.release("lane", index, fd)
    row = wait_rows(1)[0]
    assert row["job_id"] is None
    assert row["repo"] is None


def test_repo_short_name_only_no_paths(hw, monkeypatch):
    """Возврат 1 Codex: в repo попадает только короткое имя, путь не пишется никогда."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo-a")
    fd, index = hw.acquire("lane", ["работа"], announce=None)
    hw.release("lane", index, fd)
    monkeypatch.setenv("GITHUB_REPOSITORY", "/outside/workdir")
    fd, index = hw.acquire("lane", ["работа"], announce=None)
    hw.release("lane", index, fd)
    rows = wait_rows(2)
    assert rows[0]["repo"] == "repo-a"
    assert rows[1]["repo"] == "workdir"
    assert "/outside" not in waits_path().read_text(encoding="utf-8")


def test_foreign_job_id_format_gives_null(hw, monkeypatch):
    """job_id пишется только формата генератора hw-run; чужой — null (возврат 1)."""
    monkeypatch.setenv("HW_RUN_JOB_ID", "not-a-job")
    fd, index = hw.acquire("lane", ["работа"], announce=None)
    hw.release("lane", index, fd)
    assert wait_rows(1)[0]["job_id"] is None


def test_surrogate_env_ascii_log_and_grant_ok(hw, monkeypatch):
    """Возврат 1 Codex: суррогаты/невалидный UTF-8 в env не роняют выдачу слота
    (суррогат в HW_RUN_JOB_ID) и не выходят из функции журнала наружу: строка либо
    нет, либо целиком ASCII. (Суррогат в GITHUB_REPOSITORY ломает ещё запись ждущего
    round-0 — _write_json ensure_ascii=False, вне рамки этого возврата.)"""
    monkeypatch.setenv("HW_RUN_JOB_ID", "job-bad\udcff")
    fd, index = hw.acquire("lane", ["работа"], announce=None)  # не поднимает
    hw.release("lane", index, fd)
    assert wait_rows(1)  # строка от потока-демона появилась
    text = waits_path().read_text(encoding="utf-8")
    assert text.isascii()
    assert json.loads(text.splitlines()[-1])["job_id"] is None  # суррогат не проходит формат

    # функция журнала отдельно: суррогат и в repo не выходит наружу
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo\udcff")
    hw._log_slot_wait("lane", 1, True)  # не поднимает
    assert waits_path().read_text(encoding="utf-8").isascii()


def test_slow_wait_log_does_not_delay_grant(hw, monkeypatch):
    """Возврат 2 Codex: медленная запись журнала не задерживает выдачу слота.
    _log_slot_wait подменён на полсекунды сна; acquire возвращается быстрее 0.1 с.
    Окружение выдачи подменено, как в команде Codex: _slot_held_by_ancestor,
    _free_slots, resources, _ahead, _repo_admission — тест про журнал, не про машину."""

    real_log = hw._log_slot_wait

    def crawling_log(kind, waited_s, granted, *rest):
        time.sleep(0.5)  # «медленный» журнал: синхронный вызов дал бы acquire >= 0.5 с
        real_log(kind, waited_s, granted, *rest)

    monkeypatch.setattr(hw, "_log_slot_wait", crawling_log)
    monkeypatch.setattr(hw, "_slot_held_by_ancestor", lambda kind: None)
    monkeypatch.setattr(hw, "_ahead", lambda kind, path, explicit_only=False: 0)

    def instant_resources(kind=None):
        return {"load_ok": True, "load1": 0.0, "cores": 8, "mem_ok": True,
                "cpu_ok": True, "cpu_psi": 0.0, "io_ok": True, "io_psi": 0.0,
                "available_mib": 1 << 20}

    monkeypatch.setattr(hw, "resources", instant_resources)

    @contextmanager
    def admitted(_kind, _index, *args, **kwargs):
        yield True

    monkeypatch.setattr(hw, "_repo_admission", admitted)

    def fake_free_slots(kind, skip=(), verify_pins=None):
        # контракт настоящего _free_slots: живой fd под flock, выдача им и возвращается
        fd = os.open(str(waits_path().parent / f"fake-slot-{kind}"),
                     os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd, 0

    monkeypatch.setattr(hw, "_free_slots", fake_free_slots)

    started = time.monotonic()
    fd, index = hw.acquire("lane", ["работа"], announce=None)
    elapsed = time.monotonic() - started
    hw.release("lane", index, fd)
    assert elapsed < 0.1, f"acquire ждал журнал {elapsed:.3f} с"


def test_timeout_writes_not_granted_row(hw, monkeypatch):
    monkeypatch.setenv("HW_RUN_JOB_ID", "job-20261123T130000-def456")
    monkeypatch.setitem(hw.SLOTS, "tests", 1)
    held = threading.Event()
    holder_failed = []

    def hold():
        try:
            fd, index = hw.acquire("tests", ["держатель"], announce=None)
            held.set()
            time.sleep(5)
            hw.release("tests", index, fd)
        except Exception as exc:  # поток не молчит: падение держателя видно в тесте
            holder_failed.append(exc)
            held.set()

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert held.wait(timeout=10), f"держатель не занял слот: {holder_failed}"
    started = time.monotonic()
    with pytest.raises(hw.PermitTimeout):
        hw.acquire("tests", ["терпеливый"], announce=None, timeout_s=0.5)
    assert time.monotonic() - started >= 0.4
    # строки (держатель и отказ) пишет поток-демон — ждём появление отказа
    deadline = time.monotonic() + 5.0
    refused: list[dict] = []
    while time.monotonic() < deadline:
        refused = [row for row in read_waits() if row["granted"] is False]
        if refused:
            break
        time.sleep(0.01)
    assert len(refused) == 1
    row = refused[0]
    assert row["kind"] == "tests"
    assert row["job_id"] == "job-20261123T130000-def456"
    assert row["waited_s"] >= 0


def test_unwritable_waits_log_does_not_break_grant(hw):
    (Path(os.environ["HW_PERMIT_DIR"]) / "waits.jsonl").parent.mkdir(parents=True, exist_ok=True)
    (Path(os.environ["HW_PERMIT_DIR"]) / "waits.jsonl").mkdir()  # путь занят каталогом
    fd, index = hw.acquire("lane", ["работа"], announce=None)  # не поднимает: журнал — наблюдение
    hw.release("lane", index, fd)  # выдача состоялась, сбой журнала её не тронул


def fifo_read_quiet(rfd: int, timeout_s: float = 5.0) -> bytes:
    """Чтение FIFO без ложного EAGAIN (возврат 2): попытка записи из потока-демона
    может быть в полёте — fd уже открыт, fstat ещё не отверг; read без данных при
    живом писателе даёт BlockingIOError. Ждём завершения единственной попытки:
    после её отказа писателей нет — read возвращает b\"\" (EOF)."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            return os.read(rfd, 4096)
        except BlockingIOError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.01)


def test_fifo_without_reader_does_not_delay_grant(hw):
    """Возврат 1 Codex: FIFO вместо waits.jsonl — выдача не задерживается (открытие
    неблокирующее, без читателя открытие на запись сразу даёт отказ) — тест укладывается
    в 2 с."""
    os.makedirs(waits_path().parent, exist_ok=True)
    os.mkfifo(waits_path())
    started = time.monotonic()
    fd, index = hw.acquire("lane", ["работа"], announce=None)
    elapsed = time.monotonic() - started
    hw.release("lane", index, fd)
    assert elapsed <= 2.0
    assert stat.S_ISFIFO(os.stat(waits_path()).st_mode)
    rfd = os.open(waits_path(), os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert fifo_read_quiet(rfd) == b""  # в FIFO ничего не написано
    finally:
        os.close(rfd)


def test_fifo_with_reader_gets_no_log_write(hw):
    """Возврат 1 Codex: даже с читателем в FIFO журнал не пишется — после открытия fstat
    показывает не обычный файл, запись нет."""
    os.makedirs(waits_path().parent, exist_ok=True)
    os.mkfifo(waits_path())
    rfd = os.open(waits_path(), os.O_RDONLY | os.O_NONBLOCK)  # читатель: открытие на запись пройдёт
    try:
        fd, index = hw.acquire("lane", ["работа"], announce=None)
        hw.release("lane", index, fd)
        assert fifo_read_quiet(rfd) == b""  # ни байта в FIFO
    finally:
        os.close(rfd)


def test_symlinked_parent_directory_gets_no_write(hw, monkeypatch):
    """Возврат 1 Codex: каталог состояния через симлинк — записи нет (журнал не пишется
    мимо проверенного каталога), выдача слота при этом работает."""
    real = Path(os.environ["HW_PERMIT_DIR"]).parent / "real-state"
    real.mkdir()
    link = real.parent / "link-state"
    link.symlink_to(real)
    monkeypatch.setenv("HW_PERMIT_DIR", str(link / "slots"))
    mod = _load()  # перечитать SLOT_DIR с новым каталогом
    fd, index = mod.acquire("lane", ["работа"], announce=None)
    mod.release("lane", index, fd)
    assert not (real / "slots" / "waits.jsonl").exists()


def test_wrong_mode_or_type_gets_no_write(hw):
    """Возврат 1 Codex: существующий файл чужого режима (не приватного 0600) не пишется."""
    waits_path().parent.mkdir(parents=True, exist_ok=True)
    path = waits_path()
    path.write_text("{}\n", encoding="utf-8")
    os.chmod(path, 0o644)
    fd, index = hw.acquire("lane", ["работа"], announce=None)
    hw.release("lane", index, fd)
    assert path.read_text(encoding="utf-8") == "{}\n"  # ни байта не дописано


def test_thread_start_failure_never_breaks_grant(hw, monkeypatch):
    """Возврат 3 Codex: нельзя завести поток журнала (RuntimeError) — выдача идёт."""
    def boom(self):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(threading.Thread, "start", boom)
    hw._log_slot_wait_bg("lane", 1, True)  # не бросает


def test_bg_log_uses_slot_dir_at_grant_time(hw, monkeypatch, tmp_path):
    """Возврат 3 Codex (класс «поток читает глобаль позже»): каталог журнала снимается
    в момент выдачи; смена SLOT_DIR до записи потоком строку не уводит."""
    gate = threading.Event()
    real_log = hw._log_slot_wait

    def held(*args):
        gate.wait(2)
        real_log(*args)
    monkeypatch.setattr(hw, "_log_slot_wait", held)
    first = Path(hw.SLOT_DIR)
    hw._log_slot_wait_bg("lane", 0, True)
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    monkeypatch.setattr(hw, "SLOT_DIR", other)
    gate.set()
    for _ in range(50):
        if (first / "waits.jsonl").exists():
            break
        time.sleep(0.02)
    assert (first / "waits.jsonl").exists()
    assert not (other / "waits.jsonl").exists()


# --- #1144: ожидание, прерванное сигналом до выдачи слота ------------------------


def test_sigterm_during_wait_leaves_one_line_and_signal_death(hw, tmp_path):
    """Внешний `timeout` (SIGTERM) во время ожидания слота: в stderr одна строка —
    слот не выдан, команда не запускалась, сколько ждали, последняя причина;
    процесс завершается самим сигналом (rc -15), как без обработчика, — коды
    выхода и порядок завершения не меняются. Строка «жду слот» идёт отдельным
    стоком, поэтому stderr содержит только строку прерывания."""
    import re
    import select
    import signal
    import subprocess
    import sys

    sink = tmp_path / "announce-sink"
    code = (
        "import fcntl, importlib.util, os, sys\n"
        f"spec = importlib.util.spec_from_file_location('h', {str(MODULE)!r})\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "m.resources = lambda kind=None: {\n"
        "    'available_mb': 30000, 'load1': 1.0, 'cores': 8, 'mem_ok': True,\n"
        "    'load_ok': True, 'cpu_ok': True, 'io_ok': True, 'cpu_psi': 0.0, 'io_psi': 0.0}\n"
        "os.makedirs(str(m.SLOT_DIR), exist_ok=True)\n"
        "hold = os.open(str(m._slot_path('tests', 0)), os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(hold, fcntl.LOCK_EX)\n"
        "print('READY', flush=True)\n"
        "sink = open(sys.argv[1], 'w', encoding='utf-8')\n"
        "m.acquire('tests', ['команда'], announce=sink)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(sink)],
        env=dict(os.environ, HW_PERMIT_SLOTS_TESTS="1"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        ready, _r, _e = select.select([proc.stdout], [], [], 30)
        assert ready, "потомок не дошёл до ожидания слота"
        assert proc.stdout.readline().strip() == "READY"
        # строка ожидания с причиной доказывает: причина круга уже посчитана
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if sink.exists() and "слоты заняты" in sink.read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        else:
            pytest.fail("потомок не начал ждать слот")
        time.sleep(1.2)  # ждали не меньше секунды
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == -signal.SIGTERM, f"rc={proc.returncode}"
    lines = [x for x in proc.stderr.read().splitlines() if x]
    assert len(lines) == 1, lines
    line = lines[0]
    assert line.startswith("error: вид tests: ждали ")
    assert "(пришёл сигнал SIGTERM)" in line
    assert "слот не выдан" in line and "команда не запускалась" in line
    assert re.search(r"ждали [1-9]\d* с", line), line
    assert "последняя причина: слоты заняты" in line
    announced = sink.read_text(encoding="utf-8")
    assert "жду слот tests" in announced  # ожидание было видно и до сигнала


def test_wait_log_records_allowlisted_reasons_only(hw):
    """P0 телеметрия: waits.jsonl принимает только allowlist-коды причин ожидания с секундами > 0."""
    hw._log_slot_wait(
        "lane", 15, True,
        reasons={"cgroup_memory": 10.4, "cpu_psi": 5, "secret_cmd": 99, "load": 0, "priority": True},
    )
    rows = [json.loads(line) for line in waits_path().read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["reasons"] == {"cgroup_memory": 10, "cpu_psi": 5}
    hw._log_slot_wait("lane", 0, True, reasons={"unknown": 5})
    rows = [json.loads(line) for line in waits_path().read_text(encoding="utf-8").splitlines()]
    assert "reasons" not in rows[-1]


def test_acquire_timeout_writes_reason_codes_to_waits_jsonl(hw, monkeypatch):
    """При таймауте acquire в waits.jsonl фиксируются измеренные секунды причин ожидания (без ложного priority=ci)."""
    import io
    now = [0.0]

    def fake_monotonic():
        return now[0]

    def fake_sleep(sec):
        now[0] += sec

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(hw, "_my_priority", lambda: "local")
    monkeypatch.setattr(hw.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(hw, "_slot_held_by_ancestor", lambda kind: None)
    monkeypatch.setattr(hw, "_ahead", lambda kind, path, explicit_only=False, **kw: 0)
    monkeypatch.setattr(hw, "resources", lambda kind=None: {
        "load_ok": True, "load1": 1.0, "cores": 8, "mem_ok": False,
        "available_mb": 30000, "available_mib": 30000, "cpu_ok": False,
        "cpu_psi": 40.0, "io_ok": True, "io_psi": 0.0,
    })
    monkeypatch.setattr(hw, "_log_slot_wait_bg", lambda kind, w, g, reasons=None: hw._log_slot_wait(kind, w, g, reasons=reasons))
    with pytest.raises(hw.PermitTimeout):
        hw.acquire("lane", ["echo", "x"], take_slot=False, timeout_s=2.0, announce=io.StringIO(), sleep=fake_sleep)
    rows = [json.loads(line) for line in waits_path().read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["granted"] is False
    assert rows[-1]["waited_s"] == 2
    assert rows[-1]["reasons"] == {"cgroup_memory": 2, "cpu_psi": 2}
    # Проверка точного маппинга REFUSED_LOCK / REFUSED_URGENT / REFUSED_RESERVE
    ok_res = {"mem_ok": True, "available_mb": 30000, "cpu_ok": True, "io_ok": True}
    assert hw._wait_reason_codes("tests", ok_res, True, 3, (), True, True, True, False, hw.REFUSED_LOCK, False) == ["slot_full"]
    assert hw._wait_reason_codes("tests", ok_res, True, 3, (), True, True, True, False, hw.REFUSED_URGENT_BUSY, False) == ["priority"]
    assert hw._wait_reason_codes("tests", ok_res, True, 3, (), True, True, True, False, hw.REFUSED_RESERVE, False) == ["host_memory"]
