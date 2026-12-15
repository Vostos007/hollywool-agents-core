"""Учёт зарезервированной памяти и PSI ввода-вывода для вида tests (шаг Б2).

Допуск под замком вида: свободно сейчас минус сумма (резерв минус текущее у каждого
держателя) не меньше нужного. Старый и новый код работают с общим каталогом слотов.
"""
import os

import pytest

from orchestration.tests.test_hw_permit_repo_limit import (  # noqa: F401  (фикстуры)
    _ci, _hold, _try, fds, hw, old_hw,
)
from orchestration.tests.test_hw_permit_mem_reaper import hw as psi_hw  # noqa: F401


@pytest.fixture(autouse=True)
def _calm_system(hw, monkeypatch):
    """По умолчанию система спокойна (счётчик страниц не меняется); шторм задают сами тесты."""
    monkeypatch.setattr(hw, "_page_churn", lambda: 0)


def _holder_with_reserve(hw, fds, index, mb, repo="example/other", run="1"):
    fd = _hold(hw, fds, index, repo=repo, run=run)
    rec = hw._read_holder("tests", index)
    rec.pop("age_sec", None)
    rec["reserved_mb"] = mb
    hw._write_json(hw._holder_path("tests", index), rec)
    return fd


def test_two_holders_reserved_everything_third_waits_despite_free_memory(hw, fds, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 5000)
    _holder_with_reserve(hw, fds, 1, 5000)
    # свободно 10000, но 10000 уже обещано двум держателям: на 1000 не остаётся
    assert _try(hw) is None


def test_third_goes_when_reserve_leaves_room(hw, fds, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 4000)
    _holder_with_reserve(hw, fds, 1, 4000)
    assert _try(hw) == 2  # 10000 - 8000 = 2000 >= 1000


def test_holder_current_usage_is_not_counted_twice(hw, fds, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 5000)
    _holder_with_reserve(hw, fds, 1, 5000)
    # держатели уже заняли 4500 МБ из 5000 каждый: MemAvailable их уже учёл
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 4500, raising=False)
    assert _try(hw) == 2  # 10000 - 2*500 = 9000 >= 1000


def test_current_above_reserve_never_gives_negative_outstanding(hw, fds, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "9000")
    _holder_with_reserve(hw, fds, 0, 1000)
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 8000, raising=False)
    assert _try(hw) == 1  # outstanding = 0, а не -7000; 10000 >= 9000


def test_need_larger_than_free_waits_even_without_holders(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "20000")
    assert _try(hw) is None


def test_without_env_reserve_nothing_changes(hw, fds, monkeypatch):
    monkeypatch.delenv("HW_PERMIT_RESERVE_MB", raising=False)
    _holder_with_reserve(hw, fds, 0, 5000)
    _holder_with_reserve(hw, fds, 1, 5000)
    assert _try(hw) == 2


@pytest.mark.parametrize("raw", ["", "0", "-5", "abc", "1e3", "nan", " "])
def test_bad_env_reserve_is_ignored(hw, fds, monkeypatch, raw):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", raw)
    _holder_with_reserve(hw, fds, 0, 5000)
    _holder_with_reserve(hw, fds, 1, 5000)
    assert _try(hw) == 2


@pytest.mark.parametrize("junk", ["много", -100, True, None, [1], 1e99, float("nan")])
def test_junk_reserved_in_record_counts_as_zero(hw, fds, monkeypatch, junk):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, junk)
    _holder_with_reserve(hw, fds, 1, junk)
    assert _try(hw) == 2


def test_holder_record_carries_reserve_only_when_set(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1500")
    fd, index = hw.acquire("tests", ["pytest"], timeout_s=1, sleep=lambda _: None)
    try:
        assert hw._read_holder("tests", index)["reserved_mb"] == 1500
    finally:
        hw.release("tests", index, fd)
    monkeypatch.delenv("HW_PERMIT_RESERVE_MB")
    fd, index = hw.acquire("tests", ["pytest"], timeout_s=1, sleep=lambda _: None)
    try:
        assert "reserved_mb" not in hw._read_holder("tests", index)
    finally:
        hw.release("tests", index, fd)


def test_reserve_is_not_applied_to_lane_and_review(hw, fds, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "20000")
    for kind in ("lane", "review"):
        fd, index = hw.acquire(kind, ["панель"], timeout_s=1, sleep=lambda _: None)
        try:
            assert "reserved_mb" not in hw._read_holder(kind, index)
        finally:
            hw.release(kind, index, fd)


def test_reserve_check_runs_under_admission_lock(hw, monkeypatch):
    """Проверка свободного и запись себя идут под тем же замком, что и лимит репозитория."""
    import fcntl
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _ci(monkeypatch, "example/agents", "1")
    seen = []
    real = hw._write_json

    def spy(path, data):
        if path == hw._holder_path("tests", 0):
            other = os.open(hw.SLOT_DIR / "tests.admission", os.O_RDWR)
            try:
                with pytest.raises(OSError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append(True)
            finally:
                os.close(other)
        real(path, data)

    monkeypatch.setattr(hw, "_write_json", spy)
    assert _try(hw) == 0
    assert seen


def test_reserve_works_without_ci_repo_env(hw, fds, monkeypatch):
    """Локальный запуск (без GITHUB_REPOSITORY) тоже учитывает резерв."""
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "6000")
    _holder_with_reserve(hw, fds, 0, 5000)
    assert _try(hw) is None  # 10000 - 5000 = 5000 < 6000


def test_wait_line_names_the_reserve(hw, fds, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    monkeypatch.setattr(hw, "ANNOUNCE_SEC", 0)
    _holder_with_reserve(hw, fds, 0, 5000)
    _holder_with_reserve(hw, fds, 1, 5000)
    lines = []
    with pytest.raises(hw.PermitTimeout) as exc:
        hw.acquire("tests", ["pytest"], timeout_s=0.05, sleep=lambda _: None,
                   announce=type("S", (), {"write": lambda s, t: lines.append(t),
                                           "flush": lambda s: None})())
    assert "резерв" in str(exc.value)


# --- совместимость: общий каталог слотов, две версии кода --------------------------


def test_new_code_reads_old_holder_without_reserve(hw, old_hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "9000")
    fd, index = old_hw.acquire("tests", ["старый pytest"])
    try:
        assert "reserved_mb" not in hw._read_holder("tests", index)
        assert _try(hw) == 1  # старый ничего не резервировал: считается нулём
    finally:
        old_hw.release("tests", index, fd)


def test_old_code_ignores_reserve_of_new_holder_and_status_works(hw, old_hw, monkeypatch, capsys):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "9000")
    fd, index = hw.acquire("tests", ["новый pytest"])
    try:
        assert index == 0
        assert old_hw._read_holder("tests", 0)["reserved_mb"] == 9000
        assert old_hw.cmd_status() == 0
        old_fd, old_index = old_hw.acquire("tests", ["старый рядом"], timeout_s=0.05,
                                           sleep=lambda _: None)
        try:
            assert old_index == 1  # старый допуск резерва не знает
        finally:
            old_hw.release("tests", old_index, old_fd)
        # а новый ждущий видит резерв нового держателя
        assert _try(hw) is None
    finally:
        hw.release("tests", index, fd)


def test_status_shows_reserve(hw, monkeypatch, capsys):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1234")
    fd, index = hw.acquire("tests", ["pytest"])
    try:
        assert hw.cmd_status() == 0
        assert "1234" in capsys.readouterr().out
    finally:
        hw.release("tests", index, fd)


# --- PSI ввода-вывода ---------------------------------------------------------------


def _io_file(mod):
    return mod.CGROUP_ROOT / "system.slice/example-worker.service/io.pressure"


def test_io_psi_is_read_like_cpu_psi(psi_hw, monkeypatch):
    _io_file(psi_hw).write_text("some avg10=1.00 avg60=42.50 avg300=0 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n")
    assert psi_hw._io_pressure_psi() == 42.5
    assert psi_hw.resources()["io_psi"] == 42.5


@pytest.mark.parametrize("body", [None, "x\n", "some avg10=0 total=0\n", "full avg60=1 total=0\n",
                                  "some avg60=nan total=0\n", "some avg60=-1 total=0\n",
                                  "some avg60=101 total=0\n"])
def test_io_psi_unknown_values(psi_hw, body):
    if body is not None:
        _io_file(psi_hw).write_text(body)
    assert psi_hw._io_pressure_psi() is None
    assert psi_hw.resources()["io_psi"] is None


def test_io_threshold_blocks_tests_only_by_measurement(psi_hw, monkeypatch):
    monkeypatch.setattr(psi_hw, "MAX_IO_PSI", 20.0, raising=False)
    monkeypatch.setattr(psi_hw, "_meminfo_fields", lambda: {"MemAvailable": 8_000_000})
    _io_file(psi_hw).write_text("some avg60=50.0 total=0\n")
    res = psi_hw.resources("tests")
    assert res["io_ok"] is False
    _io_file(psi_hw).write_text("some avg60=5.0 total=0\n")
    assert psi_hw.resources("tests")["io_ok"] is True


def test_io_unknown_never_blocks_and_never_grants(psi_hw, monkeypatch):
    monkeypatch.setattr(psi_hw, "MAX_IO_PSI", 20.0, raising=False)
    assert psi_hw.resources("tests")["io_ok"] is True  # нет измерения: порога нет


def test_io_threshold_default_is_off(psi_hw):
    assert psi_hw.MAX_IO_PSI == 0
    _io_file(psi_hw).write_text("some avg60=99.0 total=0\n")
    assert psi_hw.resources("tests")["io_ok"] is True


def test_acquire_waits_on_io_pressure_for_tests_not_for_lane(hw, monkeypatch):
    monkeypatch.setattr(hw, "resources", lambda kind=None: {
        "mem_ok": True, "cpu_ok": True, "load_ok": True, "io_ok": False, "io_psi": 60.0,
        "load1": 0, "cores": 8, "available_mb": 10000, "cpu_psi": 0,
    })
    assert _try(hw) is None
    fd, index = hw.acquire("lane", ["панель"], timeout_s=1, sleep=lambda _: None)
    hw.release("lane", index, fd)


def test_ci_priority_does_not_bypass_measured_io_pressure(hw, monkeypatch):
    _ci(monkeypatch, "example/agents", "1")
    monkeypatch.setattr(hw, "resources", lambda kind=None: {
        "mem_ok": True, "cpu_ok": True, "load_ok": True, "io_ok": False, "io_psi": 60.0,
        "load1": 0, "cores": 8, "available_mb": 10000, "cpu_psi": 0,
    })
    assert _try(hw) is None


def test_fake_resources_without_io_fields_still_admit(hw):
    assert _try(hw) == 0  # старые подложные словари без io_ok


# --- круг 2: свежий замер под замком и память листа cgroup -------------------------


def _fake_res(hw, monkeypatch, available):
    calls = []

    def res(kind=None):
        calls.append(kind)
        return {"mem_ok": True, "cpu_ok": True, "load_ok": True, "load1": 0, "cores": 8,
                "available_mb": available(len(calls)), "cpu_psi": 0}

    monkeypatch.setattr(hw, "resources", res)
    return calls


def test_free_memory_is_measured_again_under_the_lock(hw, fds, monkeypatch):
    """Держатель занял свой резерв между замером в цикле и допуском: 5000 МБ уже не свободны."""
    _holder_with_reserve(hw, fds, 0, 6000)
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 6000)  # резерв выбран целиком
    _fake_res(hw, monkeypatch, lambda n: 4000)  # свежий замер: осталось 4000
    with hw._repo_admission("tests", 1, 5000, 10000) as allowed:  # 10000 — устаревший замер
        assert allowed is False


def test_holders_are_read_before_free_memory(hw, fds, monkeypatch):
    """Порядок замеров: потребление держателей, потом свободная память (рост лишь осторожнее)."""
    _holder_with_reserve(hw, fds, 0, 6000)
    order = []
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: order.append("holder") or 0)
    _fake_res(hw, monkeypatch, lambda n: order.append("free") or 10000)
    with hw._repo_admission("tests", 1, 1000, 10000):
        pass
    assert order == ["holder", "free", "holder", "free"]


def test_unmeasured_fresh_memory_waits(hw, monkeypatch):
    def boom(kind=None):
        raise OSError("нет замера")
    monkeypatch.setattr(hw, "resources", boom)
    with hw._repo_admission("tests", 0, 1000, 10000) as allowed:
        assert allowed is False


def _leaf_rec(tmp_path, anon_bytes, **extra):
    leaf = tmp_path / "leaf"
    leaf.mkdir(exist_ok=True)
    (leaf / "memory.stat").write_text(f"file 99999999999\nanon {anon_bytes}\n", encoding="utf-8")
    return {"kind": "tests", "slot": 0, "cg_leaf": str(leaf), "cg_ino": 1, "boot_id": "b", **extra}


def test_cgroup_holder_current_is_counted(hw, tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "_leaf_check", lambda rec, kind, index: ("busy", ""))
    assert hw._holder_current_mb(_leaf_rec(tmp_path, 6000 * 1024 * 1024)) == 6000


def test_cgroup_holder_reserve_fully_used_does_not_block(hw, fds, monkeypatch, tmp_path):
    """Свободно 5000, резерв 6000 уже занят целиком листом: на 1000 места хватает."""
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 6000)
    rec = hw._read_holder("tests", 0)
    rec.pop("age_sec", None)
    rec.update(_leaf_rec(tmp_path, 6000 * 1024 * 1024))
    hw._write_json(hw._holder_path("tests", 0), rec)
    monkeypatch.setattr(hw, "_leaf_check", lambda rec, kind, index: ("busy", ""))
    _fake_res(hw, monkeypatch, lambda n: 5000)
    assert _try(hw) == 1


@pytest.mark.parametrize("tag", ["gone", "unknown", "drained"])
def test_cgroup_unconfirmed_leaf_stays_conservative(hw, tmp_path, monkeypatch, tag):
    monkeypatch.setattr(hw, "_leaf_check", lambda rec, kind, index: (tag, "x"))
    assert hw._holder_current_mb(_leaf_rec(tmp_path, 6000 * 1024 * 1024)) == 0


def test_cgroup_unreadable_or_junk_stat_is_zero(hw, tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "_leaf_check", lambda rec, kind, index: ("busy", ""))
    rec = _leaf_rec(tmp_path, "мусор")
    assert hw._holder_current_mb(rec) == 0
    rec["cg_leaf"] = str(tmp_path / "нет")
    assert hw._holder_current_mb(rec) == 0
    assert hw._holder_current_mb({"kind": "tests", "slot": "x", "cg_leaf": "/a", "cg_ino": 1}) == 0


def _fake_proc(tmp_path, pids, pss_kib, rss_pages, file_kib=0):
    for pid in pids:
        d = tmp_path / "proc" / str(pid)
        d.mkdir(parents=True)
        (d / "smaps_rollup").write_text(f"Rss: 1 kB\nPss: {pss_kib + file_kib} kB\nPss_Anon: {pss_kib} kB\nPss_File: {file_kib} kB\n", encoding="utf-8")
        (d / "statm").write_text(f"1 {rss_pages} 1 1 0 1 0\n", encoding="utf-8")
    return str(tmp_path / "proc")


def test_forked_shared_pages_are_not_counted_twice(hw, tmp_path, monkeypatch):
    """Два процесса делят 6000 МиБ: RSS каждого 6000 (итого 12000), PSS по 3000 (итого 6000)."""
    pids = [4000001, 4000002]
    root = _fake_proc(tmp_path, pids, 3000 * 1024, 6000 * 1024 * 1024 // os.sysconf("SC_PAGE_SIZE"))
    monkeypatch.setattr(hw, "_PROC_ROOT", root, raising=False)
    monkeypatch.setattr(hw, "_group_members", lambda pgid: pids)
    assert hw._holder_current_mb({"pgid": 4000001}) == 6000


def test_forked_shared_pages_reserve_outstanding_stays_positive(hw, tmp_path, monkeypatch):
    pids = [4000001, 4000002]
    root = _fake_proc(tmp_path, pids, 3000 * 1024, 6000 * 1024 * 1024 // os.sysconf("SC_PAGE_SIZE"))
    monkeypatch.setattr(hw, "_PROC_ROOT", root, raising=False)
    monkeypatch.setattr(hw, "_group_members", lambda pgid: pids)
    # резерв 10000, занято по PSS 6000: ещё обещано 4000, а не 0
    assert hw._reserve_outstanding([{"reserved_mb": 10000, "pgid": 4000001}]) == 4000


def test_unreadable_pss_counts_zero_not_rss(hw, tmp_path, monkeypatch):
    pids = [4000001]
    root = _fake_proc(tmp_path, pids, 1, 999999)
    (tmp_path / "proc" / "4000001" / "smaps_rollup").unlink()
    monkeypatch.setattr(hw, "_PROC_ROOT", root, raising=False)
    monkeypatch.setattr(hw, "_group_members", lambda pgid: pids)
    assert hw._holder_current_mb({"pgid": 4000001}) == 0


def test_file_cache_pss_does_not_shrink_outstanding_reserve(hw, tmp_path, monkeypatch):
    """Файловый PSS уже входит в MemAvailable: он не уменьшает обещанную анонимную память."""
    pids = [4000001]
    root = _fake_proc(tmp_path, pids, 0, 1, file_kib=6000 * 1024)
    monkeypatch.setattr(hw, "_PROC_ROOT", root, raising=False)
    monkeypatch.setattr(hw, "_group_members", lambda pgid: pids)
    assert hw._holder_current_mb({"pgid": 4000001}) == 0
    assert hw._reserve_outstanding([{"reserved_mb": 6000, "pgid": 4000001}]) == 6000


def test_missing_pss_anon_line_counts_zero(hw, tmp_path, monkeypatch):
    pids = [4000001]
    root = _fake_proc(tmp_path, pids, 1, 1)
    (tmp_path / "proc" / "4000001" / "smaps_rollup").write_text("Pss: 9999999 kB\n", encoding="utf-8")
    monkeypatch.setattr(hw, "_PROC_ROOT", root, raising=False)
    monkeypatch.setattr(hw, "_group_members", lambda pgid: pids)
    assert hw._holder_current_mb({"pgid": 4000001}) == 0


# --- круг 3: согласованность замеров, память ждущего CI, единицы ---------------------


def test_growth_then_release_between_measurements_keeps_the_promise(hw, fds, monkeypatch):
    """Держатель вырос до 6000 перед замером потребления и освободил память до замера свободной."""
    _holder_with_reserve(hw, fds, 0, 6000)
    seen = iter([6000, 0])  # до замера свободной памяти 6000, после неё 0
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: next(seen))
    _fake_res(hw, monkeypatch, lambda n: 12000)
    with hw._repo_admission("tests", 1, 9000, 10000) as allowed:  # реально допустимо лишь 6000
        assert allowed is False


def test_release_then_growth_between_measurements_also_stays_conservative(hw, fds, monkeypatch):
    _holder_with_reserve(hw, fds, 0, 6000)
    seen = iter([0, 6000])
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: next(seen))
    _fake_res(hw, monkeypatch, lambda n: 10000)
    with hw._repo_admission("tests", 1, 5000, 10000) as allowed:  # 10000 - 6000 < 5000? нет: 4000
        assert allowed is False
    seen = iter([0, 6000])
    with hw._repo_admission("tests", 1, 4000, 10000) as allowed:
        assert allowed is True


def _ci_waiter_with_need(hw, name, need, repo="example/c", run="1"):
    from orchestration.tests.test_hw_permit_repo_limit import _wait_rec
    path = _wait_rec(hw, name, repo=repo, run=run)
    rec = __import__("json").loads(path.read_text(encoding="utf-8"))
    if need is not None:
        rec["need_mb"] = need
    hw._write_json(path, rec)
    return path


def test_local_does_not_yield_to_ci_that_memory_cannot_admit(hw, fds, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 5000, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 0)
    _fake_res(hw, monkeypatch, lambda n: 10000)
    _ci_waiter_with_need(hw, "c1", 7000)  # свободно 10000 - обещано 5000 = 5000 < 7000
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 0
    assert _try(hw) == 2


def test_local_still_yields_to_ci_that_memory_can_admit(hw, fds, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 5000, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 0)
    _fake_res(hw, monkeypatch, lambda n: 10000)
    _ci_waiter_with_need(hw, "c1", 4000)
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 1
    assert _try(hw) is None


def test_ci_waiter_without_need_counts_as_before(hw, fds, monkeypatch):
    _ci_waiter_with_need(hw, "c1", None)
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 1


def test_waiter_record_carries_need_only_when_reserve_set(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1500")
    path = hw._wait_here("tests", ["pytest"])
    assert __import__("json").loads(path.read_text(encoding="utf-8"))["need_mb"] == 1500
    monkeypatch.delenv("HW_PERMIT_RESERVE_MB")
    path = hw._wait_here("tests", ["pytest"])
    assert "need_mb" not in __import__("json").loads(path.read_text(encoding="utf-8"))


def test_memory_units_are_mib_not_thousands_of_kib(psi_hw, monkeypatch):
    """6000 МиБ = 6144000 КиБ: в МиБ их 6000, а не 6144 (деление на 1000)."""
    monkeypatch.setattr(psi_hw, "_meminfo_fields", lambda: {"MemAvailable": 6000 * 1024})
    assert psi_hw.resources("tests")["available_mib"] == 6000
    assert psi_hw._fresh_available_mb("tests") == 6000


def test_boundary_request_above_real_mib_is_denied(psi_hw, monkeypatch):
    monkeypatch.setattr(psi_hw, "_meminfo_fields", lambda: {"MemAvailable": 6000 * 1024})
    monkeypatch.setattr(psi_hw, "_live_holders", lambda kind, skip_index=None: [])
    with psi_hw._repo_admission("tests", 0, 6100, 6144) as allowed:  # 6144 — прежняя завышенная цифра
        assert allowed is False
    with psi_hw._repo_admission("tests", 0, 6000, 6144) as allowed:
        assert allowed is True


def test_occupy_release_occupy_between_probes_counts_full_reserve(hw, fds, monkeypatch):
    """Занято 6000, освобождено перед чтением MemAvailable, занято снова: согласованности нет."""
    _holder_with_reserve(hw, fds, 0, 6000)
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 6000)  # оба замера держателя видят 6000
    _fake_res(hw, monkeypatch, lambda n: 12000 if n == 1 else 6000)  # между замерами свободно 12000, затем 6000
    with hw._repo_admission("tests", 1, 9000, 12000) as allowed:
        assert allowed is False  # доступно после восстановления резерва 6000 - 6000 = 0


def test_stable_probes_still_credit_current_usage(hw, fds, monkeypatch):
    _holder_with_reserve(hw, fds, 0, 6000)
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 6000)
    _fake_res(hw, monkeypatch, lambda n: 6000)
    with hw._repo_admission("tests", 1, 5000, 12000) as allowed:
        assert allowed is True  # резерв занят целиком и виден в замере: засчитан


def test_ci_admissibility_uses_consistent_probes(hw, fds, monkeypatch):
    """Держатель вырос 2000 -> 6000, пока мерили; свободно 10000 -> 6000: CI с 7000 не проходит."""
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 6000, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 6000)  # к моменту замера держателя он уже вырос
    _fake_res(hw, monkeypatch, lambda n: 10000 if n == 1 else 6000)
    _ci_waiter_with_need(hw, "c1", 7000)
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 0


def _churning(step):
    state = {"n": 0}

    def fn():
        state["n"] += step
        return state["n"]
    return fn


def test_repeated_equal_probes_without_calm_counter_count_full_reserve(hw, fds, monkeypatch):
    """Освобождено перед каждым чтением MemAvailable, занято снова: замеры равны, покоя нет."""
    _holder_with_reserve(hw, fds, 0, 6000)
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 6000)
    _fake_res(hw, monkeypatch, lambda n: 12000)  # оба чтения свободной памяти равны
    monkeypatch.setattr(hw, "_page_churn", _churning(1_500_000))  # 6000 МиБ выделено и освобождено
    with hw._repo_admission("tests", 1, 9000, 12000) as allowed:
        assert allowed is False  # реально доступно 6000


def test_unreadable_churn_counter_counts_full_reserve(hw, fds, monkeypatch):
    _holder_with_reserve(hw, fds, 0, 6000)
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 6000)
    _fake_res(hw, monkeypatch, lambda n: 12000)
    monkeypatch.setattr(hw, "_page_churn", lambda: None)
    with hw._repo_admission("tests", 1, 9000, 12000) as allowed:
        assert allowed is False


def test_ci_yield_counts_full_reserve_when_probes_equal_but_churning(hw, fds, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 6000, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 6000)
    _fake_res(hw, monkeypatch, lambda n: 12000)
    monkeypatch.setattr(hw, "_page_churn", _churning(1_500_000))
    _ci_waiter_with_need(hw, "c1", 7000)
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 0


def test_small_repeated_release_within_tolerance_is_not_credited_in_admission(hw, fds, monkeypatch):
    """Держатель на 6000 освобождает 32 МиБ перед каждым чтением и занимает снова: churn 128 МиБ."""
    _holder_with_reserve(hw, fds, 0, 6000)
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 6000)
    _fake_res(hw, monkeypatch, lambda n: 6032)
    monkeypatch.setattr(hw, "_page_churn", _churning(128 * 256))
    with hw._repo_admission("tests", 1, 6016, 12000) as allowed:
        assert allowed is False  # реально свободно 6000


def test_small_repeated_release_within_tolerance_is_not_credited_in_ci_yield(hw, fds, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 6000, repo="example/a", run="1")
    _hold(hw, fds, 1, repo="example/b", run="1")
    monkeypatch.setattr(hw, "_holder_current_mb", lambda rec: 6000)
    _fake_res(hw, monkeypatch, lambda n: 6032)
    monkeypatch.setattr(hw, "_page_churn", _churning(128 * 256))
    _ci_waiter_with_need(hw, "c1", 6016)
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 0


def test_page_churn_reads_vmstat_and_ignores_garbage(hw, tmp_path, monkeypatch):
    monkeypatch.undo()
    (tmp_path / "vmstat").write_text("pgfree 10\npgalloc_normal 5\npgalloc_dma 1\nnr_free_pages 99\n")
    monkeypatch.setattr(hw, "_PROC_ROOT", str(tmp_path))
    assert hw._page_churn() == 16
    (tmp_path / "vmstat").write_text("pgfree x\n")
    assert hw._page_churn() is None
    monkeypatch.setattr(hw, "_PROC_ROOT", str(tmp_path / "none"))
    assert hw._page_churn() is None


def _shared_proc(tmp_path, pids, pss_kib, anon_kib):
    for pid in pids:
        d = tmp_path / "proc" / str(pid)
        d.mkdir(parents=True)
        (d / "smaps_rollup").write_text(f"Pss_Anon: {pss_kib} kB\nAnonymous: {anon_kib} kB\n", encoding="utf-8")
    return str(tmp_path / "proc")


def _set_pgid(hw, index):
    rec = hw._read_holder("tests", index)
    rec.pop("age_sec", None)
    rec["pgid"] = 4000001
    rec.pop("cg_leaf", None)
    rec.pop("cg_ino", None)
    hw._write_json(hw._holder_path("tests", index), rec)


def _overcounted_holder(hw, tmp_path, monkeypatch):
    """Родитель и потомок делят 6000 МиБ: доля сменилась между чтениями, сумма 9000 при 6000."""
    pids = [4000001, 4000002]
    root = _shared_proc(tmp_path, pids, 4500 * 1024, 6000 * 1024)
    monkeypatch.setattr(hw, "_PROC_ROOT", root, raising=False)
    monkeypatch.setattr(hw, "_group_members", lambda pgid: pids)
    monkeypatch.setattr(hw, "_page_churn", _churning(64 * 256))


def test_shared_anon_sequential_reading_is_not_credited(hw, tmp_path, monkeypatch):
    _overcounted_holder(hw, tmp_path, monkeypatch)
    assert hw._holder_current_mb({"pgid": 4000001}) == 0


def test_shared_anon_overcount_does_not_admit_in_admission(hw, fds, tmp_path, monkeypatch):
    _overcounted_holder(hw, tmp_path, monkeypatch)
    _holder_with_reserve(hw, fds, 0, 9000)
    _set_pgid(hw, 0)
    _fake_res(hw, monkeypatch, lambda n: 6000)
    with hw._repo_admission("tests", 1, 5000, 12000) as allowed:
        assert allowed is False


def test_shared_anon_overcount_does_not_yield_in_ci(hw, fds, tmp_path, monkeypatch):
    _overcounted_holder(hw, tmp_path, monkeypatch)
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 9000, repo="example/a", run="1")
    _set_pgid(hw, 0)
    _hold(hw, fds, 1, repo="example/b", run="1")
    _fake_res(hw, monkeypatch, lambda n: 6000)
    _ci_waiter_with_need(hw, "c1", 5000)
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 0


def _many_small_slack_proc(tmp_path, count):
    """Каждый процесс в пределах допуска (PSS на 1 МиБ меньше Anonymous), сумма погрешности велика."""
    pids = list(range(4100000, 4100000 + count))
    for pid in pids:
        d = tmp_path / "proc" / str(pid)
        d.mkdir(parents=True)
        (d / "smaps_rollup").write_text("Pss_Anon: 2048 kB\nAnonymous: 3072 kB\n", encoding="utf-8")
    return pids


def test_summed_pss_slack_over_many_pids_is_not_credited(hw, tmp_path, monkeypatch):
    pids = _many_small_slack_proc(tmp_path, 200)
    monkeypatch.setattr(hw, "_PROC_ROOT", str(tmp_path / "proc"), raising=False)
    monkeypatch.setattr(hw, "_group_members", lambda pgid: pids)
    assert hw._holder_current_mb({"pgid": 4000001}) == 0


def test_summed_pss_slack_over_many_pids_does_not_admit(hw, fds, tmp_path, monkeypatch):
    pids = _many_small_slack_proc(tmp_path, 200)
    monkeypatch.setattr(hw, "_PROC_ROOT", str(tmp_path / "proc"), raising=False)
    monkeypatch.setattr(hw, "_group_members", lambda pgid: pids)
    monkeypatch.setattr(hw, "_page_churn", _churning(64 * 256))
    _holder_with_reserve(hw, fds, 0, 600)
    _set_pgid(hw, 0)
    _fake_res(hw, monkeypatch, lambda n: 6000)
    with hw._repo_admission("tests", 1, 5700, 12000) as allowed:
        assert allowed is False


def test_summed_pss_slack_over_many_pids_does_not_yield_in_ci(hw, fds, tmp_path, monkeypatch):
    pids = _many_small_slack_proc(tmp_path, 200)
    monkeypatch.setattr(hw, "_PROC_ROOT", str(tmp_path / "proc"), raising=False)
    monkeypatch.setattr(hw, "_group_members", lambda pgid: pids)
    monkeypatch.setattr(hw, "_page_churn", _churning(64 * 256))
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _holder_with_reserve(hw, fds, 0, 600, repo="example/a", run="1")
    _set_pgid(hw, 0)
    _hold(hw, fds, 1, repo="example/b", run="1")
    _fake_res(hw, monkeypatch, lambda n: 6000)
    _ci_waiter_with_need(hw, "c1", 5700)
    assert hw._ci_admissible("tests", hw.SLOT_DIR / "none.json") == 0


def test_permit_holder_usage_is_measured_by_its_process_group(hw, tmp_path, monkeypatch):
    """permit() не ведёт группу: без mem_pgid занятое считалось бы ещё и обещанным."""
    pids = [4000001, 4000002]
    root = _fake_proc(tmp_path, pids, 2000 * 1024, 2000 * 1024 * 1024 // os.sysconf("SC_PAGE_SIZE"))
    monkeypatch.setattr(hw, "_PROC_ROOT", root, raising=False)
    monkeypatch.setattr(hw, "_group_members", lambda pgid: pids)
    assert hw._reserve_outstanding([{"reserved_mb": 4096, "mem_pgid": 4000001}]) == 96


def test_memory_group_field_does_not_become_a_cancel_target(hw):
    """mem_pgid только для замера: отмена и проверка пустоты его не видят."""
    assert hw._record_group_state({"mem_pgid": 4000001, "reserved_mb": 1}, "tests", 0) is None


def test_holder_record_carries_measuring_group_only_with_reserve(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    monkeypatch.setattr(hw, "_memory_ok", lambda *a, **k: True, raising=False)
    fd, index = hw.acquire("tests", ["x"])
    try:
        rec = hw._read_holder("tests", index)
        assert rec["reserved_mb"] == 1000 and rec["mem_pgid"] == os.getpgid(0)
    finally:
        hw.release("tests", index, fd)
    monkeypatch.delenv("HW_PERMIT_RESERVE_MB")
    fd, index = hw.acquire("tests", ["x"])
    try:
        assert "mem_pgid" not in hw._read_holder("tests", index)
    finally:
        hw.release("tests", index, fd)
