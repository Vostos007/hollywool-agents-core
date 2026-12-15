"""Ожидание слота видно в журнале по ходу (#650): строка «жду слот» называет держателей слотов
(короткое имя репозитория и возраст, без команд, путей и pid). Строку собирает только чтение:
без замков слотов и уборки записей. Только вымышленные значения."""
import json
import time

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
