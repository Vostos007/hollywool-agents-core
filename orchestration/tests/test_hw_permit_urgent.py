"""Аварийный проход urgent для вида tests (шаг Б3).

Urgent первым ждёт обычный слот и учитывает резерв в общем бюджете памяти.
Срок работы обязателен и гасит дерево тем же _terminate_*. Старый и новый код работают
с общим каталогом слотов (закреплённая копия модуля до задачи).
"""
import base64
import hashlib
import importlib.util
import json
import os
import runpy
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

from orchestration.tests.test_hw_permit_repo_limit import (  # noqa: F401  (фикстуры)
    _ci, _hold, _try, _load, _wait_rec, fds, hw,
)

REPO = Path(__file__).resolve().parents[2]
RUN_TESTS = REPO / ".github" / "checks" / "run_tests.py"
OLD_COPY_SHA256 = "1b37d0b8e0be74e83574f91847d6f51433aa719682450eb98c91e4b49b6c17f8"
URGENT = 3  # первый индекс за пределами обычных слотов


@pytest.fixture(autouse=True)
def _calm_system(hw, monkeypatch):
    monkeypatch.setattr(hw, "_page_churn", lambda: 0)
    # CI задаёт свой резерв на весь шаг pytest; тестам нужен только тот, что они ставят сами
    monkeypatch.delenv("HW_PERMIT_RESERVE_MB", raising=False)


@pytest.fixture()
def old_hw(hw, tmp_path):
    """Закреплённая копия модуля до Б3; подмена файла это падение, не skip."""
    data = zlib.decompress(base64.b64decode("".join(OLD_COPY_B64Z)))
    assert hashlib.sha256(data).hexdigest() == OLD_COPY_SHA256, "копия модуля изменена"
    path = tmp_path / "old_hw_permit_b3.py"
    path.write_bytes(data)
    mod = _load(path, "hw_permit_old_copy_b3")
    mod.resources = lambda kind=None: {
        "mem_ok": True, "cpu_ok": True, "load_ok": True,
        "load1": 0, "cores": 8, "available_mb": 10000, "cpu_psi": 0,
    }
    return mod


def _fill(hw, fds, repo="example/storefront", run="1"):
    for index in range(3):
        _hold(hw, fds, index, repo=repo, run=run)


def _hold_urgent(hw, fds, index, repo="example/a", run="1"):
    """Чужой держатель с пометкой urgent (запись нового кода)."""
    fd = _hold(hw, fds, index, repo=repo, run=run)
    rec = hw._read_holder("tests", index)
    rec["urgent"] = True
    hw._write_json(hw._holder_path("tests", index), rec)
    return fd


def _urgent(hw, monkeypatch, mb=1000):
    monkeypatch.setattr(hw, "URGENT_RESERVE_MB", mb, raising=False)


def _try_urgent(hw, timeout=0.05):
    try:
        fd, index = hw.acquire("tests", ["аварийный pytest"], timeout_s=timeout,
                               sleep=lambda _: None, urgent=True)
    except hw.PermitTimeout:
        return None
    hw.release("tests", index, fd)
    return index


# --- проход ---------------------------------------------------------------------


def test_urgent_waits_when_all_normal_slots_busy(hw, fds, monkeypatch):
    _urgent(hw, monkeypatch)
    _fill(hw, fds)
    assert _try(hw) is None
    assert _try_urgent(hw) is None


def test_urgent_passes_despite_own_repo_limit(hw, fds, monkeypatch):
    _urgent(hw, monkeypatch)
    _ci(monkeypatch, "example/storefront", "9")
    _hold(hw, fds, 0, repo="example/storefront", run="1")
    assert _try_urgent(hw) == 1


def test_normal_never_takes_urgent_place(hw, fds, monkeypatch):
    _urgent(hw, monkeypatch)
    _fill(hw, fds)
    assert _try(hw) is None
    assert not hw._holder_path("tests", URGENT).exists()


def test_second_urgent_waits_while_first_sits_in_a_regular_slot(hw, fds, monkeypatch):
    _urgent(hw, monkeypatch)
    _hold_urgent(hw, fds, 0)
    assert _try_urgent(hw) is None


def test_urgent_prefers_free_regular_slot_visible_to_old_code(hw, old_hw, monkeypatch):
    _urgent(hw, monkeypatch, 1500)
    fd, index = hw.acquire("tests", ["аварийный"], urgent=True)
    try:
        assert index == 0  # обычный слот: только там держателя видит старый допуск
        holder = old_hw._read_holder("tests", 0)
        assert holder["urgent"] is True and holder["reserved_mb"] == 1500
    finally:
        hw.release("tests", index, fd)


def test_urgent_records_flag_and_reserve(hw, fds, monkeypatch):
    _urgent(hw, monkeypatch, 1500)
    fd, index = hw.acquire("tests", ["аварийный"], urgent=True)
    try:
        assert index == 0
        holder = json.loads(hw._holder_path("tests", index).read_text(encoding="utf-8"))
        assert holder["urgent"] is True and holder["reserved_mb"] == 1500
    finally:
        hw.release("tests", index, fd)


def test_urgent_waiter_record_is_ci_priority_with_flag(hw, fds, monkeypatch):
    _urgent(hw, monkeypatch)
    _hold_urgent(hw, fds, 0)
    seen = {}

    class Peeked(Exception):
        pass

    def peek(_):
        for path in hw._waiters_dir("tests").glob("*.json"):
            seen.update(json.loads(path.read_text(encoding="utf-8")))
        raise Peeked  # запись прочитана на первом же круге ожидания — выходим, срока нет

    # Без срока: при timeout_s=0.01 нагруженный раннер CI истекал раньше первого sleep, и запись
    # не читалась (KeyError: 'priority', прогон 47657349960, #650).
    with pytest.raises(Peeked):
        hw.acquire("tests", ["аварийный"], timeout_s=None, sleep=peek, urgent=True)
    assert seen["priority"] == "ci" and seen["urgent"] is True
    assert not list(hw._waiters_dir("tests").glob("*.json"))  # запись ожидающего снята и при выходе по исключению


def test_urgent_waits_when_budget_has_no_room(hw, monkeypatch):
    _urgent(hw, monkeypatch, 20000)  # свободно 10000
    assert _try_urgent(hw) is None


# --- резерв внутри бюджета -------------------------------------------------------


def _reserve_of(hw, index, mb):
    rec = hw._read_holder("tests", index)
    rec.pop("age_sec", None)
    rec["reserved_mb"] = mb
    hw._write_json(hw._holder_path("tests", index), rec)


def test_normal_goes_when_room_remains_after_reserve(hw, fds, monkeypatch):
    _urgent(hw, monkeypatch, 4000)
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    _hold(hw, fds, 0, repo="example/o", run="1")
    _reserve_of(hw, 0, 4000)  # 6000 >= 5000
    assert _try(hw) == 1


def test_without_urgent_reserve_nothing_changes(hw, fds, monkeypatch):
    monkeypatch.setattr(hw, "URGENT_RESERVE_MB", 0, raising=False)
    monkeypatch.delenv("HW_PERMIT_RESERVE_MB", raising=False)
    _hold(hw, fds, 0, repo="example/o", run="1")
    _reserve_of(hw, 0, 9900)
    assert _try(hw) == 1


def test_urgent_holder_does_not_block_normal_runs_of_its_repo(hw, fds, monkeypatch):
    _urgent(hw, monkeypatch, 1000)
    _ci(monkeypatch, "example/storefront", "1")
    _hold(hw, fds, 0, repo="example/storefront", run="2")
    rec = hw._read_holder("tests", 0)
    rec.pop("age_sec", None)
    rec["urgent"] = True
    hw._write_json(hw._holder_path("tests", 0), rec)
    assert _try(hw) == 1


def test_urgent_waiter_makes_local_yield(hw, fds, monkeypatch):
    _urgent(hw, monkeypatch)
    _hold(hw, fds, 0, repo="example/o", run="1")
    wdir = hw._waiters_dir("tests")
    wdir.mkdir(parents=True, exist_ok=True)
    fields = hw._read_stat_fields(os.getpid())
    rec = {"cmd": "аварийный", "kind": "tests", "priority": "ci", "urgent": True,
           "pid": os.getpid(), "cwd": "/x", "started": "2026-11-05T01:00:00+0000",
           "boot_id": hw._boot_id(), "pid_start": int(fields[hw._STARTTIME_IDX])}
    hw._write_json(wdir / "u.json", rec)
    assert hw._ci_admissible("tests", wdir / "me.json") == 1


@pytest.mark.parametrize("need,blocked", [(20000, False), (4000, True)])
def test_plan_ci_yields_only_to_admissible_urgent(hw, monkeypatch, need, blocked):
    _ci(monkeypatch, "example/ci", "1")
    urgent = _wait_rec(hw, "urgent", priority="ci")
    rec = json.loads(urgent.read_text(encoding="utf-8"))
    rec.update(urgent=True, need_mb=need)
    hw._write_json(urgent, rec)
    if blocked:
        with pytest.raises(hw.PermitTimeout):
            hw.acquire("tests", ["ci"], plan={"created": 1, "id": "auto"},
                       timeout_s=0, sleep=lambda _: None)
    else:
        fd, index = hw.acquire("tests", ["ci"], plan={"created": 1, "id": "auto"},
                               timeout_s=0, sleep=lambda _: None)
        hw.release("tests", index, fd)


def test_ahead_prioritizes_later_urgent_over_older_ci_and_local(hw):
    ci = _wait_rec(hw, "ci", priority="ci")
    local = _wait_rec(hw, "local", priority="local")
    urgent = _wait_rec(hw, "urgent", priority="ci")
    rec = json.loads(urgent.read_text(encoding="utf-8"))
    rec["urgent"] = True
    hw._write_json(urgent, rec)
    os.utime(ci, (100, 100))
    os.utime(local, (200, 200))
    os.utime(urgent, (300, 300))
    assert hw._ahead("tests", urgent) == 0
    assert hw._ahead("tests", ci) >= 1


# --- срок работы ----------------------------------------------------------------


def test_urgent_without_runtime_limit_is_refused(hw, capsys):
    rc, admission = hw.run_result("tests", [sys.executable, "-c", "pass"], urgent=True)
    assert rc == 2 and admission is False
    assert "max-runtime" in capsys.readouterr().err
    assert not hw._holder_path("tests", URGENT).exists()


def test_cli_urgent_requires_runtime_and_tests_kind(hw, capsys):
    assert hw.main(["run", "--kind", "tests", "--urgent", "true"]) == 2
    assert hw.main(["run", "--kind", "lane", "--urgent", "--max-runtime", "5",
                    "true"]) == 2
    assert hw.main(["run", "--kind", "tests", "--urgent", "--max-runtime", "0",
                    "true"]) == 2
    err = capsys.readouterr().err
    assert err.count("error") >= 3


def test_runtime_limit_kills_whole_tree_and_frees_place(hw, fds, tmp_path, monkeypatch):
    _urgent(hw, monkeypatch)
    mark = tmp_path / "grand.pid"
    code = ("import subprocess,sys,time;"
            "p=subprocess.Popen(['sleep','300']);"
            f"open({str(mark)!r},'w').write(str(p.pid));time.sleep(300)")
    t0 = time.monotonic()
    rc, admission = hw.run_result("tests", [sys.executable, "-c", code],
                                  urgent=True, max_runtime_s=1.5)
    assert rc == 124 and admission is False
    assert time.monotonic() - t0 < 30
    grand = int(mark.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and hw._alive(grand):
        time.sleep(0.05)
    assert not hw._alive(grand)
    assert not hw._holder_path("tests", URGENT).exists()
    assert _try_urgent(hw) == 0  # слот свободен


def test_urgent_normal_exit_returns_command_rc(hw, monkeypatch):
    _urgent(hw, monkeypatch)
    rc, admission = hw.run_result("tests", [sys.executable, "-c", "raise SystemExit(7)"],
                                  urgent=True, max_runtime_s=30)
    assert (rc, admission) == (7, False)


def test_max_runtime_also_works_for_non_urgent(hw):
    rc, _ = hw.run_result("tests", [sys.executable, "-c", "import time;time.sleep(300)"],
                          max_runtime_s=1)
    assert rc == 124


# --- status ----------------------------------------------------------------------


def test_status_shows_urgent_place(hw, monkeypatch, capsys):
    _urgent(hw, monkeypatch)
    fd, index = hw.acquire("tests", ["аварийный"], urgent=True)
    try:
        assert hw.cmd_status() == 0
        out = capsys.readouterr().out
        assert "urgent" in out
        assert hw.cmd_status(json_output=True) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["kinds"]["tests"]["urgent"]["pid"] == os.getpid()
        assert len(data["kinds"]["tests"]["held"]) == 3
    finally:
        hw.release("tests", index, fd)


# --- старый и новый код в общем каталоге ----------------------------------------


def test_new_urgent_waits_while_old_code_holds_all_slots(hw, old_hw, monkeypatch):
    _urgent(hw, monkeypatch)
    held = [old_hw.acquire("tests", ["старый pytest"]) for _ in range(3)]
    try:
        assert sorted(i for _, i in held) == [0, 1, 2]
        assert "urgent" not in old_hw._read_holder("tests", 0)
        assert _try_urgent(hw) is None
    finally:
        for fd, index in held:
            old_hw.release("tests", index, fd)


def test_old_code_works_beside_new_urgent_holder(hw, old_hw, monkeypatch, capsys):
    _urgent(hw, monkeypatch)
    fd, index = hw.acquire("tests", ["аварийный"], urgent=True)
    try:
        assert index == 0
        assert old_hw.cmd_status() == 0  # старый status не падает на записи urgent
        capsys.readouterr()
        got = [old_hw.acquire("tests", ["старый рядом"], timeout_s=0.05, sleep=lambda _: None)
               for _ in range(2)]
        try:
            assert sorted(i for _, i in got) == [1, 2]  # urgent занял один из обычных слотов
        finally:
            for ofd, oindex in got:
                old_hw.release("tests", oindex, ofd)
        assert old_hw._waiters("tests") == []
    finally:
        hw.release("tests", index, fd)


def test_old_code_reads_urgent_waiter_record(hw, old_hw, fds, monkeypatch):
    _urgent(hw, monkeypatch)
    _hold_urgent(hw, fds, 0)
    seen = []

    class Peeked(Exception):
        pass

    def peek(_):
        seen.extend(old_hw._waiters("tests"))
        seen.append(old_hw._ci_waiting("tests", hw.SLOT_DIR / "none.json"))
        raise Peeked  # прочитано на первом круге ожидания; без срока — нагрузка не истечёт раньше (#650)

    with pytest.raises(Peeked):
        hw.acquire("tests", ["аварийный"], timeout_s=None, urgent=True, sleep=peek)
    assert seen and seen[-1] is True  # старый видит обычного CI-ждущего, не падает


def test_new_code_reads_old_records_and_old_waiter(hw, old_hw, monkeypatch):
    _urgent(hw, monkeypatch, 4000)
    fd, index = old_hw.acquire("tests", ["старый pytest"])
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "1000")
    try:
        assert "reserved_mb" not in old_hw._read_holder("tests", index)
        assert _try(hw) == 1  # запись без резерва считается нулём
        assert _try_urgent(hw) == 1  # свободный обычный слот первым
    finally:
        old_hw.release("tests", index, fd)


@pytest.mark.parametrize("priority", ["ci", "local"])
def test_waiting_urgent_precedes_normal_budget(hw, old_hw, monkeypatch, priority):
    _urgent(hw, monkeypatch, 0)
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "5000")
    monkeypatch.setenv("HW_PERMIT_PRIORITY", priority)
    monkeypatch.setattr(hw, "resources", lambda kind=None: {
        "mem_ok": True, "cpu_ok": True, "load_ok": True, "load1": 0,
        "cores": 8, "available_mb": 5000, "cpu_psi": 0,
    })
    waiter = hw._wait_here("tests", ["urgent"], urgent=True)
    other = waiter.with_name("other.json")
    waiter.rename(other)
    waiter = other
    try:
        assert old_hw._waiters("tests")
        assert _try(hw) is None
    finally:
        waiter.unlink(missing_ok=True)


@pytest.mark.parametrize("priority", ["ci", "local"])
def test_old_can_overtake_waiting_urgent_but_budget_is_preserved(hw, old_hw, monkeypatch, priority):
    _urgent(hw, monkeypatch, 6000)
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "5000")
    monkeypatch.setenv("HW_PERMIT_PRIORITY", priority)
    waiter = hw._wait_here("tests", ["urgent"], urgent=True)
    # Acquire creates its own waiter path; retain the first record independently.
    waiter_copy = waiter.with_name("waiting-urgent.json")
    waiter.rename(waiter_copy)
    fd = None
    try:
        fd, index = old_hw.acquire("tests", ["old"], timeout_s=0.1, sleep=lambda _: None)
        assert old_hw._read_holder("tests", index)["reserved_mb"] == 5000
        assert _try_urgent(hw) is None  # 5000 + 6000 exceeds 10000
        old_hw.release("tests", index, fd)
        fd = None
        assert _try_urgent(hw) == 0
    finally:
        if fd is not None:
            old_hw.release("tests", index, fd)
        waiter_copy.unlink(missing_ok=True)


def test_urgent_takes_first_released_old_slot(hw, old_hw, monkeypatch):
    _urgent(hw, monkeypatch, 0)
    held = [old_hw.acquire("tests", ["old"]) for _ in range(3)]
    try:
        assert _try_urgent(hw) is None
        fd, index = held[1]
        old_hw.release("tests", index, fd)
        held[1] = None
        assert _try_urgent(hw) == index
    finally:
        for item in held:
            if item is not None:
                old_hw.release("tests", item[1], item[0])


@pytest.mark.parametrize("dead", [False, True])
def test_old_counts_urgent_reserve_until_tree_clean(hw, old_hw, monkeypatch, dead):
    _urgent(hw, monkeypatch, 8000)
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "5000")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    fd, index = hw.acquire("tests", ["urgent"], urgent=True)
    try:
        rec = hw._read_record("tests", index)
        rec.update(hw._group_identity(child.pid))
        if dead:
            rec["pid"] = 99999999
        hw._write_json(hw._holder_path("tests", index), rec)
        hw._leave_pending("tests", index, fd)
        fd = None
        monkeypatch.setattr(old_hw, "_terminate_record", lambda *a: old_hw.GroupState(
            "unknown", "cleanup unconfirmed", (), False))
        assert old_hw._read_holder("tests", index)["reserved_mb"] == 8000
        with pytest.raises(old_hw.PermitTimeout):
            old_hw.acquire("tests", ["old"], timeout_s=0.05, sleep=lambda _: None)
    finally:
        if fd is not None:
            hw.release("tests", index, fd)
        child.kill()
        child.wait()


# --- run_tests.py ------------------------------------------------------------------


def _run_script(monkeypatch, env):
    for key in ("HW_PERMIT_URGENT", "HW_PERMIT_MAX_RUNTIME_S"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.syspath_prepend(str(REPO / "orchestration"))
    monkeypatch.chdir(REPO)
    import hw_permit
    calls = []
    monkeypatch.setattr(hw_permit, "run_result",
                        lambda kind, cmd, **kw: (calls.append(kw) or 0, False))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(RUN_TESTS), run_name="__main__")
    return exc.value.code, calls


def test_run_tests_urgent_passes_flag_and_limit(monkeypatch):
    code, calls = _run_script(monkeypatch, {"HW_PERMIT_URGENT": "1", "HW_PERMIT_MAX_RUNTIME_S": "900"})
    assert code == 0
    assert calls[0]["urgent"] is True and calls[0]["max_runtime_s"] == 900


@pytest.mark.parametrize("limit", [None, "", "0", "-3", "abc", "nan"])
def test_run_tests_urgent_without_valid_limit_refuses_before_pytest(monkeypatch, capsys, limit):
    env = {"HW_PERMIT_URGENT": "1"}
    if limit is not None:
        env["HW_PERMIT_MAX_RUNTIME_S"] = limit
    code, calls = _run_script(monkeypatch, env)
    assert code == 2 and calls == []
    assert "HW_PERMIT_MAX_RUNTIME_S" in capsys.readouterr().err


def test_run_tests_default_is_not_urgent(monkeypatch):
    code, calls = _run_script(monkeypatch, {})
    assert code == 0
    assert not calls[0].get("urgent") and calls[0].get("max_runtime_s") is None


OLD_COPY_B64Z = (
    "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"
)


# --- общий бюджет памяти: старый и новый допуск друг друга видят -------------------


def test_budget_old_admission_sees_new_urgent_holder(hw, old_hw, monkeypatch):
    """Свободно 10000, urgent держит 8000: старый допуск с нуждой 5000 обязан отказать."""
    _urgent(hw, monkeypatch, 8000)
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "5000")
    fd, index = hw.acquire("tests", ["аварийный"], urgent=True)
    try:
        with pytest.raises(old_hw.PermitTimeout):
            old_hw.acquire("tests", ["старый pytest"], timeout_s=0.05, sleep=lambda _: None)
        assert old_hw._waiters("tests") == []
    finally:
        hw.release("tests", index, fd)


def test_budget_new_urgent_sees_old_holder_reserve(hw, old_hw, monkeypatch):
    """Старый держатель обещал 8000 из 10000: urgent с нуждой 5000 обязан отказать."""
    _urgent(hw, monkeypatch, 5000)
    monkeypatch.setenv("HW_PERMIT_RESERVE_MB", "8000")
    fd, index = old_hw.acquire("tests", ["старый pytest"])
    try:
        assert _try_urgent(hw) is None
    finally:
        old_hw.release("tests", index, fd)


def test_urgent_in_regular_slot_pins_nothing(hw, monkeypatch):
    _urgent(hw, monkeypatch, 1000)
    fd, index = hw.acquire("tests", ["аварийный"], urgent=True)
    try:
        assert index == 0 and hw._pinned("tests") == set()
    finally:
        hw.release("tests", index, fd)


# --- вложенный запуск со сроком ------------------------------------------------------


def test_nested_run_with_deadline_is_refused_and_starts_nothing(hw, tmp_path, monkeypatch):
    """Слот держит предок: срок не гасил бы потомков, поэтому запуск отказан до старта."""
    _urgent(hw, monkeypatch)
    mark = tmp_path / "grand.pid"
    inner = ("import subprocess,sys,time;"
             "p=subprocess.Popen(['sleep','300']);"
             f"open({str(mark)!r},'w').write(str(p.pid));time.sleep(300)")
    orch = str(Path(hw.__file__).resolve().parent)
    outer = ("import sys;sys.path.insert(0,%r);import hw_permit as h;"
             "rc=h.run_result('tests',[sys.executable,'-c',%r],urgent=True,max_runtime_s=1.5)"
             ";sys.exit(0 if rc==(2,False) else 9)") % (orch, inner)
    rc, _ = hw.run_result("tests", [sys.executable, "-c", outer])
    assert rc == 0
    assert not mark.exists()  # внук не запускался
