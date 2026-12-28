"""Ожидание слота видно в журнале по ходу (#650): строка «жду слот» называет держателей слотов
(короткое имя репозитория и возраст, без команд, путей и pid). Строку собирает только чтение:
без замков слотов и уборки записей. Только вымышленные значения.

#1144: строка ожидания и отказ по сроку называют причину, по которой слот не выдан
именно сейчас (память, нагрузка и давление — со значением и порогом, очередь, лимит,
занятые слоты), из тех же проверок, что выдают слот; чем занята память группы —
anon, inactive_file, active_file и оба slab."""
import contextlib
import json
import os
import time

from pathlib import Path

import pytest

from orchestration.tests.test_hw_permit_repo_limit import fds, hw  # noqa: F401  (фикстуры)

OWNED_FD = 987654
FAKE_LIVE = {4242, 4343, 4444}


def _started(seconds_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - seconds_ago))


def _wait_line(hw, monkeypatch, capsys, records):
    """Строка «жду слот tests» из настоящего acquire: records (индекс → запись) лежат файлами
    держателей; их pid из FAKE_LIVE считаются живыми, замки слотов свободны."""
    for index, rec in records.items():
        path = hw._holder_path("tests", index)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec), encoding="utf-8")
    real_alive = hw._alive
    monkeypatch.setattr(hw, "_alive", lambda pid: pid in FAKE_LIVE or real_alive(pid))
    state = {"n": 0}

    def fake_resources(kind=None):
        state["n"] += 1
        return {"available_mb": 10, "load1": 1.0, "cores": 12, "mem_ok": state["n"] > 2,
                "load_ok": True, "cpu_ok": True, "cpu_psi": 0}

    monkeypatch.setattr(hw, "resources", fake_resources)
    monkeypatch.setattr(hw, "ANNOUNCE_SEC", 0)
    fd, index = hw.acquire("tests", ["команда"], sleep=lambda _: None)
    hw.release("tests", index, fd)
    return next(x for x in capsys.readouterr().err.splitlines() if x.startswith("жду слот tests"))


def test_wait_line_names_slot_holders(hw, monkeypatch, capsys):
    line = _wait_line(hw, monkeypatch, capsys, {
        1: {"pid": 4242, "cmd": "pytest --token alice:demo", "cwd": "/example.invalid",
            "repo": "example/other-repo", "started": _started(90)},
        2: {"pid": 4343, "cmd": "make secret-step", "started": _started(30)}})
    assert "держат: слот 1: other-repo, " in line and "; слот 2: локальная задача, " in line
    # чужие команды, пути и pid в минутную строку журнала CI не попадают
    for leaked in ("4242", "4343", "alice:demo", "secret-step", "example.invalid", "pytest"):
        assert leaked not in line


def test_wait_line_without_holders_has_no_empty_tail(hw, monkeypatch, capsys):
    line = _wait_line(hw, monkeypatch, capsys, {})
    assert "держат" not in line


def test_dead_holder_record_is_not_shown(hw, monkeypatch, capsys):
    line = _wait_line(hw, monkeypatch, capsys,
                      {1: {"pid": 999999999, "repo": "example/dead-repo", "started": _started(9)}})
    assert "dead-repo" not in line


def test_brief_takes_no_slot_lock_and_cleans_nothing(hw, monkeypatch):
    """Диагностика не берёт замки слотов и не убирает записи: иначе на миг занимает свободный
    слот, и параллельный acquire(timeout_s=0) получает отказ."""
    for index, pid in ((0, 999999999), (1, 4242)):
        path = hw._holder_path("tests", index)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": pid, "repo": "example/x", "started": _started(5)}), encoding="utf-8")
    real_alive = hw._alive
    monkeypatch.setattr(hw, "_alive", lambda pid: pid in FAKE_LIVE or real_alive(pid))

    taken = []

    def forbidden(*a, **k):
        taken.append(a)
        raise OSError("диагностика взяла замок слота")

    monkeypatch.setattr(hw.fcntl, "flock", forbidden)
    brief = hw._slot_holders_brief("tests")
    assert len(brief) == 1 and brief[0].startswith("слот 1: x, ")
    assert hw._holder_path("tests", 0).exists()  # мёртвую запись диагностика не трогает
    assert taken == []


@pytest.mark.parametrize("repo,expected", [
    ({"cmd": "make secret-step"}, "локальная задача"),
    ("example/ok\nsecret-step", "локальная задача"),
    ("/tmp/secret-job-name", "локальная задача"),
    ("secret-bare-name", "локальная задача"),
    ("example/other-repo", "other-repo"),
    ("example/" + "r" * 80, "r" * 64),
    ("../sample-workdir", "локальная задача"),
    ("example/..", "локальная задача"),
    ("ex.ample/repo", "локальная задача"),
])
def test_wait_line_shows_only_owner_repo_name(hw, monkeypatch, capsys, repo, expected):
    """Имя — только из полного owner/repo безопасных символов; путь, перевод строки и не строка
    дают «локальная задача»; длинное имя обрезается до 64."""
    line = _wait_line(hw, monkeypatch, capsys, {1: {"pid": 4242, "repo": repo, "started": _started(5)}})
    assert f"держат: слот 1: {expected}, " in line
    assert "secret" not in line


@pytest.mark.parametrize("started,expected", [
    ("secret-age", "возраст неизвестен"), (None, "возраст неизвестен"), (True, "возраст неизвестен"),
    ("2026-12-07T10:00:00garbage", "возраст неизвестен"), ("2026-01-01T10:00:99", "возраст неизвестен"), ("2026-12-07T10:00junk", "возраст неизвестен"),
])
def test_unparsable_started_gives_unknown_age(hw, monkeypatch, capsys, started, expected):
    line = _wait_line(hw, monkeypatch, capsys,
                      {1: {"pid": 4242, "repo": "example/r", "started": started, "age_sec": "secret"}})
    assert line.endswith(f"слот 1: r, {expected}")


def test_age_respects_timezone_offset(hw):
    """started с другим поясом: возраст считается по смещению, а не по местным часам."""
    now = time.time()
    other_tz = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - 5 * 3600 - 30)) + "-0500"
    assert 25 <= hw._started_age(other_tz) <= 40


@pytest.mark.parametrize("record", ["fifo", "null", "started-null"])
def test_broken_holder_record_appearing_during_wait_does_not_stop_acquire(hw, monkeypatch, record):
    """Во время ожидания на месте записи держателя другого слота появляется FIFO без писателя,
    JSON null или живой pid со started: null: строка «жду слот» не подвешивает и не срывает
    допуск, слот выдаётся, как на origin/main."""
    import json
    import os
    import threading
    import traceback

    path = hw._holder_path("tests", 1)
    path.parent.mkdir(parents=True, exist_ok=True)

    def plant():
        if record == "fifo":
            os.mkfifo(path)
        elif record == "null":
            path.write_text("null", encoding="utf-8")
        else:
            path.write_text(json.dumps({"pid": os.getpid(), "started": None}), encoding="utf-8")

    state = {"n": 0}

    def fake_resources(kind=None):
        state["n"] += 1
        if state["n"] == 1:
            plant()  # после проверки предка в начале acquire — запись появляется по ходу ожидания
        return {"available_mb": 10, "load1": 1.0, "cores": 12, "mem_ok": state["n"] > 2,
                "load_ok": True, "cpu_ok": True, "cpu_psi": 0}

    monkeypatch.setattr(hw, "resources", fake_resources)
    monkeypatch.setattr(hw, "ANNOUNCE_SEC", 0)
    result = {}

    def run():
        try:
            result["slot"] = hw.acquire("tests", ["команда"], sleep=lambda _: None, timeout_s=5)
        except BaseException:  # noqa: BLE001 — исход проверяется ниже
            result["error"] = traceback.format_exc()

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive(), "acquire завис на записи держателя"
    assert "error" not in result, result.get("error")
    fd, index = result["slot"]
    hw.release("tests", index, fd)


def test_admission_prints_nothing_after_the_slot_is_taken(hw, monkeypatch, capsys):
    """После выдачи слота run_result в stderr не пишет: заполненный канал не держит слот до
    запуска команды. Ожидание видно по строкам «жду слот» и в итоге шага (stats)."""
    clock = {"t": 1000.0}
    calls = {"run": 0}

    def fake_acquire(*a, **k):
        clock["t"] += 3600
        return OWNED_FD, 0

    def fake_run(*a, **k):
        calls["run"] += 1
        return 0, True

    monkeypatch.setattr(hw.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(hw, "acquire", fake_acquire)
    monkeypatch.setattr(hw, "release", lambda *a, **k: None)
    monkeypatch.setattr(hw, "_run_child_tree", fake_run)
    stats = {}
    assert hw.run_result("tests", ["x"], stats=stats) == (0, False)
    assert capsys.readouterr().err == ""
    assert calls["run"] == 1 and stats["wait_s"] == 3600


def test_orphan_holder_gets_computed_age(hw, monkeypatch):
    """Запись осиротевшей группы тоже получает вычисленный возраст, а не возраст из файла."""
    import json
    import time

    path = hw._holder_path("tests", 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    started = time.strftime("%Y-%m-%dT%H:%M", time.localtime(time.time() - 600))
    path.write_text(json.dumps({"pid": 999999999, "started": started, "age_sec": "secret-age"}), encoding="utf-8")
    monkeypatch.setattr(hw, "_record_group_state", lambda rec, kind, index: hw.GroupState("busy", "тест", (), False))
    holder = hw._read_holder("tests", 1)
    assert holder["orphan"] is True
    assert isinstance(holder["age_sec"], int) and 540 <= holder["age_sec"] <= 720


def test_record_reread_under_slot_lock_does_not_hang_on_fifo(hw):
    """Перечитка записи под замком слота (_drop_dead_record → _read_record): FIFO без писателя
    на месте записи держателя читается как отсутствующая запись, а не подвешивает поток."""
    import os
    import threading

    path = hw._holder_path("tests", 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path)
    result = {}
    worker = threading.Thread(target=lambda: result.update(rec=hw._read_record("tests", 1)), daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "_read_record завис на FIFO"
    assert result["rec"] is None


def test_group_identity_write_fails_fast_on_fifo(hw):
    """_write_group_identity после выдачи слота: FIFO на месте записи держателя даёт OSError сразу
    (дальше обычная очистка отпускает замок), а не подвешивает запуск команды."""
    import os
    import threading

    path = hw._holder_path("tests", 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path)
    result = {}

    def run():
        try:
            hw._write_group_identity("tests", 0, {"pgid": 1})
        except OSError as exc:
            result["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "_write_group_identity завис на FIFO"
    assert isinstance(result.get("error"), OSError)


def test_waiter_scan_skips_fifo(hw):
    """Записи ожидающих читаются так же: FIFO в каталоге ожидающих не подвешивает очередь."""
    import os
    import threading

    wdir = hw._waiters_dir("tests")
    wdir.mkdir(parents=True, exist_ok=True)
    os.mkfifo(wdir / "fifo.json")
    result = {}
    worker = threading.Thread(target=lambda: result.update(w=hw._waiters("tests")), daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "_waiters завис на FIFO"
    assert result["w"] == []


def test_pid_zero_or_negative_is_not_a_holder(hw, monkeypatch, capsys):
    """pid 0 или отрицательный в битой записи: os.kill проверил бы группу самого ожидающего."""
    line = _wait_line(hw, monkeypatch, capsys, {
        1: {"pid": 0, "repo": "example/zero", "started": _started(5)},
        2: {"pid": -1, "repo": "example/negative", "started": _started(5)}})
    assert "zero" not in line and "negative" not in line


def test_reading_state_needs_no_extra_descriptor(hw, monkeypatch):
    """Чтение файла состояния не берёт второй дескриптор: под замками его может не хватить, и
    живой держатель прочитался бы как отсутствующий."""
    path = hw._holder_path("tests", 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": 4242, "repo": "example/r"}), encoding="utf-8")

    def no_dup(fd):
        raise OSError(24, "EMFILE")

    monkeypatch.setattr(hw.os, "dup", no_dup)
    assert hw._read_record("tests", 1) == {"pid": 4242, "repo": "example/r"}


# --- #1144: причина, по которой слот не выдан именно сейчас ---------------------


def _why(hw, res=None, **kw):
    """Причины круга ожидания: словарь resources и решения круга acquire."""
    state = {"available_mb": 30000, "load1": 1.0, "cores": 8, "mem_ok": True,
             "load_ok": True, "cpu_ok": True, "io_ok": True, "cpu_psi": 0.0, "io_psi": 0.0}
    state.update(res or {})
    flags = {"take_slot": True, "fd": 0, "load_ok": True, "load_limit": 16.0,
             "cpu_ok": True, "io_ok": True, "deferred": False, "refused": None,
             "serialized": False}
    flags.update(kw)
    return hw._wait_reasons("tests", state, **flags)


def test_wait_reasons_each_reason_separately(hw):
    """Каждая причина называется отдельно и берётся из решений, что выдают слот;
    готовый круг — пустой список (причины нет)."""
    assert _why(hw) == []
    assert _why(hw, fd=None) == ["слоты заняты"]
    assert _why(hw, res={"load1": 99.0}, load_ok=False) == ["нагрузка 99 выше порога 16"]
    assert _why(hw, res={"available_mb": 10, "mem_ok": False}) == [
        f"память 10 МБ ниже порога {hw.MIN_AVAILABLE_MB} МБ"]
    assert _why(hw, res={"mem_ok": False}) == ["память"]  # блок не по хостовой памяти
    assert _why(hw, res={"cpu_psi": 30.0}, cpu_ok=False) == [
        f"cpu psi 30 > {hw.TESTS_MAX_CPU_PSI:g}"]
    assert _why(hw, res={"cpu_psi": None}, cpu_ok=False) == ["cpu psi unknown"]
    assert _why(hw, res={"io_psi": 40.0}, io_ok=False) == [f"io psi 40 > {hw.MAX_IO_PSI:g}"]
    assert _why(hw, deferred=True) == ["очередь впереди"]
    assert _why(hw, refused=hw.REFUSED_REPO_LIMIT) == ["лимит репозитория"]
    assert _why(hw, serialized=True) == ["сериализация"]
    assert _why(hw, refused=hw.REFUSED_RESERVE) == ["резерв памяти"]
    assert _why(hw, fd=None, res={"available_mb": 10, "mem_ok": False}) == [
        "слоты заняты", f"память 10 МБ ниже порога {hw.MIN_AVAILABLE_MB} МБ"]
    # lane и review нагрузку не гейтит — причины «нагрузка» не бывает
    lane = {"available_mb": 30000, "load1": 99.0, "cores": 8, "mem_ok": True,
            "load_ok": False, "cpu_ok": True, "io_ok": True, "cpu_psi": 0.0, "io_psi": 0.0}
    assert hw._wait_reasons("lane", lane, True, 0, False, 16.0,
                            True, True, False, None, False) == []
    # у lane порог cpu psi общий, не видовой
    assert hw._wait_reasons("lane", dict(lane, load1=1.0, load_ok=True, cpu_psi=20.0),
                            True, 0, True, 16.0, False, True, False, None, False) == [
        f"cpu psi 20 > {hw.MAX_CPU_PSI:g}"]
    # режим проверяющего: слот не просили — «слоты заняты» не называется
    assert _why(hw, take_slot=False, fd=None) == []


def test_wait_line_marks_memory_reason_with_threshold(hw, monkeypatch, capsys):
    """Память — причина ожидания: у значения в строке появляется порог."""
    line = _wait_line(hw, monkeypatch, capsys, {})
    assert f"память 10 МБ ниже порога {hw.MIN_AVAILABLE_MB} МБ" in line


def test_wait_line_marks_load_reason_with_threshold(hw, monkeypatch, capsys):
    """Нагрузка — причина ожидания: значение и порог в самой строке; память не
    причина — её порог не печатается."""
    state = {"n": 0}

    def fake_resources(kind=None):
        state["n"] += 1
        blocked = state["n"] <= 2
        return {"available_mb": 30000, "load1": 99.0 if blocked else 1.0, "cores": 12,
                "mem_ok": True, "load_ok": not blocked, "cpu_ok": True, "cpu_psi": 0}

    monkeypatch.setattr(hw, "resources", fake_resources)
    monkeypatch.setattr(hw, "ANNOUNCE_SEC", 0)
    fd, index = hw.acquire("tests", ["команда"], sleep=lambda _: None)
    hw.release("tests", index, fd)
    line = next(x for x in capsys.readouterr().err.splitlines() if x.startswith("жду слот tests"))
    assert f"причина: нагрузка 99 выше порога {hw.MAX_LOAD_PER_CORE * 12:g}" in line
    assert "ниже порога" not in line


def test_wait_line_marks_occupied_slots(hw, monkeypatch, capsys):
    """Свободного слота нет — строка ожидания называет причину: слоты заняты;
    кто именно держит, как и прежде, называет «держат: …»."""
    import fcntl
    import os

    monkeypatch.setitem(hw.SLOTS, "tests", 1)
    real_alive = hw._alive
    monkeypatch.setattr(hw, "_alive", lambda pid: pid in FAKE_LIVE or real_alive(pid))
    path = hw._holder_path("tests", 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": 4242, "repo": "example/r", "started": _started(5)}),
                    encoding="utf-8")
    hold_fd = os.open(hw._slot_path("tests", 0), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(hold_fd, fcntl.LOCK_EX)
    try:
        sleeps = []

        def capped(_):
            sleeps.append(1)
            if len(sleeps) >= 2:
                raise StopIteration

        with pytest.raises(StopIteration):
            hw.acquire("tests", ["команда"], sleep=capped)
    finally:
        os.close(hold_fd)
    line = next(x for x in capsys.readouterr().err.splitlines() if x.startswith("жду слот tests"))
    assert "причина: слоты заняты" in line
    assert "держат: слот 0: r, " in line


def test_successful_wait_keeps_base_line_as_before(hw, monkeypatch, capsys):
    """Успешная выдача печатает то же, что раньше: базовая строка со значениями,
    без error-строк и лишних пометок после выдачи."""
    line = _wait_line(hw, monkeypatch, capsys, {})
    assert line.startswith("жду слот tests, впереди 0, нагрузка 1.0, ")
    assert "память 10 МБ" in line
    assert "error" not in capsys.readouterr().err


def test_timeout_message_says_not_granted_and_last_reason(hw, monkeypatch, capsys):
    """Истёк timeout_s: строка отказа называет — слот не выдан, команда не
    запускалась, сколько ждали, последняя причина."""
    import fcntl
    import os

    monkeypatch.setitem(hw.SLOTS, "tests", 1)
    real_alive = hw._alive
    monkeypatch.setattr(hw, "_alive", lambda pid: pid in FAKE_LIVE or real_alive(pid))
    path = hw._holder_path("tests", 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": 4242, "cmd": "чужой", "repo": "example/r",
                                "started": _started(5)}), encoding="utf-8")
    hold_fd = os.open(hw._slot_path("tests", 0), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(hold_fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(hw.PermitTimeout) as excinfo:
            hw.acquire("tests", ["команда"], announce=None, timeout_s=0.4)
    finally:
        os.close(hold_fd)
    message = str(excinfo.value)
    assert "слот не выдан, команда не запускалась" in message
    assert "ждали" in message and "лимит 0.4 с" in message
    assert "последняя причина: слоты заняты" in message
    assert "держат: слот 0: pid 4242" in message


# --- #1144: чем занята память группы --------------------------------------------

_GIB = 2**30


def _stat_group(hw, monkeypatch, tmp_path, stat_text):
    """Группа orca-worker.service на подложном корне cgroup с данным memory.stat."""
    root = tmp_path / "cg"
    worker = root / "system.slice" / "orca-worker.service"
    worker.mkdir(parents=True)
    (worker / "memory.stat").write_text(stat_text, encoding="utf-8")
    monkeypatch.setattr(hw, "CGROUP_ROOT", root)
    return hw.MemoryGroup(worker, 20 * _GIB, 12 * _GIB)


def test_blocked_memory_detail_names_active_file_and_slabs(hw, monkeypatch, tmp_path):
    """Чем занята память: anon, inactive_file, active_file и оба slab, в МиБ."""
    group = _stat_group(hw, monkeypatch, tmp_path,
                        f"anon {5 * _GIB}\ninactive_file {2 * _GIB}\nactive_file {3 * _GIB}\n"
                        f"slab_reclaimable {2**20}\nslab_unreclaimable {2 * 2**20}\n")
    detail = hw._blocked_memory_detail(group)
    assert detail.startswith("orca-worker.service, ")
    assert "anon=5120 MiB" in detail
    assert "inactive_file=2048 MiB" in detail
    assert "active_file=3072 MiB" in detail
    assert "slab_reclaimable=1 MiB" in detail
    assert "slab_unreclaimable=2 MiB" in detail


def test_blocked_memory_detail_without_active_file_prints_the_rest(hw, monkeypatch, tmp_path):
    """Поля active_file нет — его в строке нет, остальные печатаются."""
    group = _stat_group(hw, monkeypatch, tmp_path,
                        f"anon {5 * _GIB}\ninactive_file {2 * _GIB}\nslab_reclaimable {2**20}\n")
    detail = hw._blocked_memory_detail(group)
    assert "anon=" in detail and "inactive_file=" in detail
    assert "slab_reclaimable=1 MiB" in detail
    assert ", active_file=" not in detail and "slab_unreclaimable" not in detail


def test_blocked_memory_detail_with_unusable_slab_prints_the_rest(hw, monkeypatch, tmp_path):
    """Негодный slab (мусор и минус) — этих полей нет, остальная статистика печатается."""
    group = _stat_group(hw, monkeypatch, tmp_path,
                        f"anon {5 * _GIB}\ninactive_file {2 * _GIB}\nactive_file {3 * _GIB}\n"
                        "slab_reclaimable nonsense\nslab_unreclaimable -5\n")
    detail = hw._blocked_memory_detail(group)
    assert "anon=" in detail and "inactive_file=" in detail
    assert "active_file=3072 MiB" in detail
    assert "slab_reclaimable" not in detail and "slab_unreclaimable" not in detail


def test_blocked_memory_detail_keeps_pair_trust_for_anon_and_inactive(hw, monkeypatch, tmp_path):
    """Прежнее условие доверия пары сохраняется: anon+inactive больше current —
    пары в строке нет, годные отдельные поля остаются."""
    group = _stat_group(hw, monkeypatch, tmp_path,
                        f"anon {11 * _GIB}\ninactive_file {2 * _GIB}\nactive_file {_GIB}\n")
    detail = hw._blocked_memory_detail(group)
    assert "anon=" not in detail and "inactive_file=" not in detail
    assert "active_file=1024 MiB" in detail
    assert detail.startswith("orca-worker.service, active_file")


@pytest.mark.parametrize("case", ["lock", "urgent_busy", "urgent_ahead", "repo_limit", "reserve"])
def test_admission_refusal_names_its_own_reason(hw, monkeypatch, tmp_path, case):
    """#1144: отказ допуска называет свою причину, а не «лимит репозитория» на всё."""
    import fcntl
    import os

    hw.SLOT_DIR.mkdir(parents=True, exist_ok=True)
    holders = {"urgent_busy": [{"urgent": True, "repo": "o/other", "run": "1"}],
               "repo_limit": [{"repo": "o/mine", "run": "1"}] * hw.REPO_LIMIT}.get(case, [])
    monkeypatch.setattr(hw, "_live_holders", lambda *a, **k: holders)
    monkeypatch.setattr(hw, "_my_repo_run", lambda: ("o/mine", "2") if case == "repo_limit" else ("", ""))
    monkeypatch.setattr(hw, "_ci_admissible", lambda *a, **k: int(case == "urgent_ahead"))
    monkeypatch.setattr(hw, "_consistent_room", lambda *a: (100, 0))
    lock = os.open(hw.SLOT_DIR / "tests.admission", os.O_RDWR | os.O_CREAT, 0o600)
    if case == "lock":
        fcntl.flock(lock, fcntl.LOCK_EX)
    refused = []
    try:
        with hw._repo_admission("tests", 0, 200 if case == "reserve" else 0, 100, refused=refused,
                                urgent=case == "urgent_busy", waiter=tmp_path / "me") as allowed:
            assert allowed is False
    finally:
        os.close(lock)
    assert refused == [{"lock": hw.REFUSED_LOCK, "urgent_busy": hw.REFUSED_URGENT_BUSY,
                        "urgent_ahead": hw.REFUSED_URGENT_AHEAD, "repo_limit": hw.REFUSED_REPO_LIMIT,
                        "reserve": hw.REFUSED_RESERVE}[case]]


def test_stat_line_without_a_value_hides_only_itself(hw, monkeypatch):
    monkeypatch.setattr(hw, "_read_small", lambda path: "anon 1048576\ninactive_file 0\nactive_file\nslab_reclaimable 1048576")
    detail = hw._blocked_memory_detail(hw.MemoryGroup(Path("/x"), 2**30, 2**29))
    assert detail == "caller/ancestor, anon=1 MiB, inactive_file=0 MiB, slab_reclaimable=1 MiB"


def test_bad_inactive_file_does_not_hide_good_anon(hw, monkeypatch):
    monkeypatch.setattr(hw, "_read_small", lambda path: "anon 1048576\ninactive_file broken")
    detail = hw._blocked_memory_detail(hw.MemoryGroup(Path("/x"), 2**30, 2**29))
    assert detail == "caller/ancestor, anon=1 MiB"


def test_multiline_holder_command_stays_on_one_line(hw, monkeypatch):
    monkeypatch.setattr(hw, "_read_holder", lambda kind, i: {"pid": 1, "cmd": "sh -c a\nb\r\n  c", "age_sec": 2})
    assert "pid 1 sh -c a b c (2 с)" in hw._slot_holders("tests")[0]
    assert "\n" not in "".join(hw._slot_holders("tests"))


@pytest.mark.parametrize("name", ["REFUSED_LOCK", "REFUSED_URGENT_BUSY", "REFUSED_URGENT_AHEAD",
                                  "REFUSED_REPO_LIMIT", "REFUSED_RESERVE"])
def test_wait_line_names_every_admission_refusal(hw, monkeypatch, capsys, name):
    """Отказ допуска назван в строке ожидания всегда, в том числе рядом с заметкой о резерве."""
    monkeypatch.setattr(hw, "_slot_held_by_ancestor", lambda kind: None)
    monkeypatch.setattr(hw, "_free_slots", lambda *a, **k: (os.open(os.devnull, os.O_RDONLY), 0))
    monkeypatch.setattr(hw, "_reserve_note", lambda *a: "; резерв памяти: 1 ГБ")
    monkeypatch.setattr(hw, "_urgent_need_mb", lambda: 100)
    monkeypatch.setattr(hw, "resources", lambda kind=None: {
        "available_mb": 30000, "load1": 1.0, "cores": 8, "mem_ok": True, "load_ok": True})

    @contextlib.contextmanager
    def refuse(*args, refused, **kwargs):
        refused.append(getattr(hw, name))
        yield False

    monkeypatch.setattr(hw, "_repo_admission", refuse)

    def stop(_):
        raise SystemExit

    with pytest.raises(SystemExit):
        hw.acquire("tests", ["x"], urgent=True, sleep=stop)
    line = next(l for l in capsys.readouterr().err.splitlines() if l.startswith("жду слот"))
    assert f"; причина: {getattr(hw, name)}" in line
    assert "; резерв памяти: 1 ГБ" in line
