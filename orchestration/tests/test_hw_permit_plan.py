"""Бронь заранее и старт по брони (наряд load-plan: пункты 1, 2 и plan sync).

Записи брони живут в том же каталоге состояния, что и слоты. Порядок очереди
ждущих со бронёй — порядок создания брони, а не прихода в очередь. Путь CI без
нового флага работает как раньше: CI бронирует себя сам в момент входа.
"""

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from orchestration.tests.test_hw_permit import hw, _holder  # noqa: F401  (фикстура)
from orchestration.tests.test_hw_permit_repo_limit import _hold, fds  # noqa: F401

REPO = Path(__file__).resolve().parents[2]
MODULE = REPO / "orchestration" / "hw_permit.py"
POLICY = json.dumps({"queue_policy": {"schema": 1, "enabled": True,
                                      "max_fast_streak": 2}})


def _native(tid, run="run_x", status="ready"):
    return {"id": tid, "run_id": run, "status": status, "deps": "[]",
            "spec": POLICY, "result": None}


def _facts_rows(ids, heavy=None, overrides=None):
    now = time.time()
    rows = {}
    for tid in ids:
        row = {"status": "ready", "risk": "ordinary", "priority": "P2",
               "deadline": None, "ready_since": now - 100, "started": False,
               "finish_small": False, "unblocks_started": [], "short_useful": False,
               "hold": False, "permission": "allowed", "capacity": "available",
               "blocker_resolved": True}
        row.update((overrides or {}).get(tid, {}))
        if heavy and tid in heavy:
            row["heavy"] = heavy[tid]
        rows[tid] = row
    return {"schema": 1, "run_id": "run_x", "observed_at": now,
            "source": "test/sync", "max_fast_streak": 2,
            "fast_completions": [], "tasks": rows}


def _sync(hw, tmp_path, tasks, facts):
    tasks_file = tmp_path / "tasks.json"
    facts_file = tmp_path / "facts.json"
    tasks_file.write_text(json.dumps(tasks), encoding="utf-8")
    facts_file.write_text(json.dumps(facts), encoding="utf-8")
    return hw.main(["plan", "sync", "--native-tasks", str(tasks_file),
                    "--facts", str(facts_file)])


# --- пункт 1: бронь заранее и расписание ----------------------------------------


def test_plan_add_prints_token_and_schedule_lists_in_order(hw, capsys):
    first = hw.plan_add("tests", "agent-a", repo="example/agents",
                        estimate_s=600, gh_requests=40)
    time.sleep(0.01)
    second = hw.plan_add("tests", "agent-b", estimate_s=300)
    assert first["id"] != second["id"] and first["created"] <= second["created"]
    assert hw.main(["plan"]) == 0
    out = capsys.readouterr().out
    assert out.index("agent-a") < out.index("agent-b")
    assert "example/agents" in out and "~600 с" in out and "gh 40" in out
    assert len([line for line in out.splitlines() if line.strip()]) <= 15


def test_schedule_capped_at_15_lines(hw, capsys):
    for index in range(20):
        hw.plan_add("gh", f"owner-{index}")
    assert hw.main(["plan"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) <= 15
    assert any("ещё" in line for line in lines)


def test_schedule_shows_expected_free_from_history(hw, fds, capsys):
    hw._plan_history_append("tests", 60, 60.0)
    _hold(hw, fds, 0)
    assert hw.main(["plan"]) == 0
    out = capsys.readouterr().out
    assert "идёт: tests слот 0" in out
    assert "ожидаемо свободен" in out


def test_plan_shows_gh_budget_remainder(hw, tmp_path, monkeypatch, capsys):
    """пункт 3: расписание показывает остаток доли запросов GitHub."""
    state = tmp_path / "budget.json"
    monkeypatch.setenv("HW_GH_BUDGET_STATE", str(state))
    assert hw.main(["plan"]) == 0
    assert "gh бюджет" not in capsys.readouterr().out  # файла нет — не выдумываем
    hour = int(time.time() // 3600)
    state.write_text(json.dumps({"schema": 1, "window": hour, "used": 100, "limit": 1500}))
    assert hw.main(["plan"]) == 0
    out = capsys.readouterr().out
    assert "gh бюджет: осталось 1400 из 1500" in out
    assert len([line for line in out.splitlines() if line.strip()]) <= 15
    state.write_text(json.dumps({"schema": 1, "window": 0, "used": 1500, "limit": 1500}))
    assert hw.main(["plan"]) == 0
    assert "осталось 1500 из 1500" in capsys.readouterr().out
    state.write_text("{broken json")
    assert hw.main(["plan"]) == 0
    assert "gh бюджет" not in capsys.readouterr().out


# --- пункт 2: старт по брони ------------------------------------------------------


def test_strict_run_refuses_without_plan(hw, monkeypatch, capsys):
    # строгий режим нарочно пропускает путь CI: внутри раннера тест проверяет локальный запуск
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("HW_PERMIT_REQUIRE_PLAN", "1")
    assert hw.main(["run", "--kind", "tests", "--", "true"]) != 0
    assert "брон" in capsys.readouterr().err.lower()


def test_run_without_plan_still_works_by_default(hw):
    assert hw.run_result("tests", ["true"])[0] == 0


def test_strict_mode_accepts_run_with_plan(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_REQUIRE_PLAN", "1")
    plan = hw.plan_add("tests", "agent-a")
    assert hw.run_result("tests", ["true"], plan_token=plan["id"])[0] == 0


def test_run_refuses_unknown_or_foreign_plan(hw, capsys):
    assert hw.run_result("tests", ["true"], plan_token="f" * 32)[0] == 2
    assert "брон" in capsys.readouterr().err.lower()
    cpu_plan = hw.plan_add("cpu", "agent-a")
    assert hw.run_result("tests", ["true"], plan_token=cpu_plan["id"])[0] == 2
    assert "вид" in capsys.readouterr().err


def test_plan_used_once_and_history_written(hw):
    plan = hw.plan_add("tests", "agent-a", estimate_s=5)
    assert hw.run_result("tests", ["true"], plan_token=plan["id"])[0] == 0
    done = hw._read_plan(plan["id"])
    assert done["state"] == "done"
    assert hw.run_result("tests", ["true"], plan_token=plan["id"])[0] == 2
    history = (hw._plans_dir() / "history.jsonl").read_text(encoding="utf-8")
    assert any(json.loads(line)["kind"] == "tests" for line in history.splitlines())


def test_ci_self_reserves_without_flag(hw, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/agents")
    assert hw.run_result("tests", ["true"])[0] == 0
    auto = [p for p in hw._all_plans() if p.get("auto")]
    assert len(auto) == 1
    assert auto[0]["state"] == "done" and auto[0]["repo"] == "example/agents"


def test_two_plan_runs_start_in_plan_order(hw, tmp_path):
    # держатели — отдельные процессы: запись с pid самого pytest сделала бы
    # порождённые запуски потомками держателя, и повторный вход прошёл бы без очереди
    holders = [_holder(hw, "tests", index) for index in range(3)]
    early = hw.plan_add("tests", "agent-early")
    time.sleep(0.02)
    late = hw.plan_add("tests", "agent-late")
    order_file = tmp_path / "order.txt"

    def spawn(plan, tag):
        err = open(tmp_path / f"err-{tag}.txt", "wb")
        return subprocess.Popen(
            [sys.executable, str(MODULE), "run", "--kind", "tests",
             "--plan", plan["id"], "--",
             "sh", "-c", f"printf {tag} >> {order_file}; sleep 0.3"],
            stdout=subprocess.DEVNULL, stderr=err)

    proc_late = spawn(late, "L")   # пришёл в очередь первым
    proc_early = spawn(early, "E")  # но его бронь старше
    waiters = hw._waiters_dir("tests")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and len(list(waiters.glob("*.json"))) < 2:
        time.sleep(0.05)
    assert len(list(waiters.glob("*.json"))) == 2, "оба ждущих должны зарегистрироваться"
    holders[0].send_signal(signal.SIGCONT)  # освобождаем слот 0
    holders[0].wait(timeout=30)
    assert proc_early.wait(timeout=60) == 0, (tmp_path / "err-E.txt").read_text()
    assert proc_late.wait(timeout=60) == 0, (tmp_path / "err-L.txt").read_text()
    for proc in holders[1:]:  # уборка остальных держателей
        proc.send_signal(signal.SIGCONT)
        proc.wait(timeout=30)
    assert order_file.read_text(encoding="utf-8") == "EL"


def test_two_ci_plan_runs_start_in_plan_order(hw, tmp_path, monkeypatch):
    """Возврат P2 (п.2): порядок брони соблюдается и у CI-приоритета.

    Оба запуска с признаком CI и своими бронями: старт в порядке создания
    брони, а не по скорости опроса свободного слота.
    """
    holders = [_holder(hw, "tests", index) for index in range(3)]
    early = hw.plan_add("tests", "ci-early")
    time.sleep(0.02)
    late = hw.plan_add("tests", "ci-late")
    order_file = tmp_path / "order.txt"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    def spawn(plan, tag):
        err = open(tmp_path / f"err-{tag}.txt", "wb")
        return subprocess.Popen(
            [sys.executable, str(MODULE), "run", "--kind", "tests",
             "--plan", plan["id"], "--",
             "sh", "-c", f"printf {tag} >> {order_file}; sleep 0.3"],
            stdout=subprocess.DEVNULL, stderr=err)

    proc_late = spawn(late, "L")   # пришёл в очередь первым, но бронь моложе
    proc_early = spawn(early, "E")
    waiters = hw._waiters_dir("tests")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and len(list(waiters.glob("*.json"))) < 2:
        time.sleep(0.05)
    assert len(list(waiters.glob("*.json"))) == 2, "оба ждущих должны зарегистрироваться"
    holders[0].send_signal(signal.SIGCONT)  # освобождаем слот 0
    holders[0].wait(timeout=30)
    assert proc_early.wait(timeout=60) == 0, (tmp_path / "err-E.txt").read_text()
    assert proc_late.wait(timeout=60) == 0, (tmp_path / "err-L.txt").read_text()
    for proc in holders[1:]:
        proc.send_signal(signal.SIGCONT)
        proc.wait(timeout=30)
    assert order_file.read_text(encoding="utf-8") == "EL"


def test_same_plan_token_second_concurrent_run_rejected(hw, tmp_path):
    """Возврат P2 (п.1): один token брони — один запуск.

    Привязка владельца атомарна под одним замком планов: из двух
    конкурентных запусков с одним token владельцем становится ровно один,
    второй отклонён с понятным текстом и кодом 2 ещё до очереди, команда
    выполняется один раз.
    """
    holders = [_holder(hw, "tests", index) for index in range(3)]
    plan = hw.plan_add("tests", "agent-a")
    order_file = tmp_path / "order.txt"

    def spawn(tag):
        err = open(tmp_path / f"err-{tag}.txt", "wb")
        return subprocess.Popen(
            [sys.executable, str(MODULE), "run", "--kind", "tests",
             "--plan", plan["id"], "--",
             "sh", "-c", f"printf {tag} >> {order_file}; sleep 0.3"],
            stdout=subprocess.DEVNULL, stderr=err)

    first, second = spawn("A"), spawn("B")
    waiters = hw._waiters_dir("tests")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not list(waiters.glob("*.json")):
        time.sleep(0.05)
    assert list(waiters.glob("*.json")), "победивший запуск должен зарегистрироваться"
    try:
        holders[0].send_signal(signal.SIGCONT)  # освобождаем слот победителю
        holders[0].wait(timeout=30)
        codes = [proc.wait(timeout=60) for proc in (first, second)]
    finally:
        for holder in holders[1:]:  # уборка: ни один держатель не остаётся остановленным
            holder.send_signal(signal.SIGCONT)
            holder.wait(timeout=30)
    assert sorted(codes) == [0, 2], codes
    assert order_file.read_text(encoding="utf-8") in ("A", "B")
    rejected_err = ((tmp_path / "err-B.txt") if codes[1] == 2
                    else (tmp_path / "err-A.txt")).read_text()
    assert "брон" in rejected_err.lower()


def test_second_run_rejected_while_plan_owner_waits(hw, tmp_path):
    """Замечание проверяющего: второй запуск не перепривязывает чужую ждущую бронь.

    Владелец A ждёт слот: запуск B с тем же token отклонён (rc 2) с понятным
    текстом, привязка владельца не тронута, A стартует ровно один раз и
    бронь завершается его запуском.
    """
    holders = [_holder(hw, "tests", index) for index in range(3)]
    plan = hw.plan_add("tests", "agent-a")
    order_file = tmp_path / "order.txt"
    first = subprocess.Popen(
        [sys.executable, str(MODULE), "run", "--kind", "tests",
         "--plan", plan["id"], "--",
         "sh", "-c", f"printf A >> {order_file}; sleep 0.3"],
        stdout=subprocess.DEVNULL, stderr=open(tmp_path / "err-A.txt", "wb"))
    second = None
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            record = hw._read_plan(plan["id"])
            if record is not None and record.get("pid") is not None:
                break
            time.sleep(0.05)
        else:
            pytest.fail("бронь не привязала владельца-запуска")
        owner_pid = record["pid"]
        second = subprocess.Popen(
            [sys.executable, str(MODULE), "run", "--kind", "tests",
             "--plan", plan["id"], "--",
             "sh", "-c", f"printf B >> {order_file}"],
            stdout=subprocess.DEVNULL, stderr=open(tmp_path / "err-B.txt", "wb"))
        assert second.wait(timeout=60) == 2
        assert "владел" in (tmp_path / "err-B.txt").read_text(encoding="utf-8").lower()
        record = hw._read_plan(plan["id"])  # владельца не трогает второй запуск
        assert record["pid"] == owner_pid and record["state"] == "waiting"
        holders[0].send_signal(signal.SIGCONT)  # освобождаем слот 0 владельцу
        holders[0].wait(timeout=30)
        assert first.wait(timeout=60) == 0, (tmp_path / "err-A.txt").read_text()
    finally:
        for proc in (first, second):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=30)
        for holder in holders[1:]:
            holder.send_signal(signal.SIGCONT)
            holder.wait(timeout=30)
    assert order_file.read_text(encoding="utf-8") == "A"
    assert hw._read_plan(plan["id"])["state"] == "done"


def test_dead_plan_owner_rebinds_and_run_starts(hw):
    """Мёртвого владельца перепривязать можно: следующий запуск стартует по брони.

    Окно гонки: допуск брони пройден, пока владелец был жив, а к моменту
    привязки он умер — привязка переходит к новому запуску, и бронь
    срабатывает (plan sync не плодит замену живому ожиданию).
    """
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait(timeout=30)
    plan = hw.plan_add("tests", "agent-a")
    record = hw._read_plan(plan["id"])
    record["pid"] = gone.pid  # владелец записан и уже мёртв
    hw._write_json(hw._plan_path(plan["id"]), record)
    assert hw._plan_bind_runner(plan["id"]) is True
    rebound = hw._read_plan(plan["id"])
    assert rebound["pid"] == os.getpid() and rebound["state"] == "waiting"
    assert hw.run_result("tests", ["true"], plan_token=plan["id"])[0] == 0
    assert hw._read_plan(plan["id"])["state"] == "done"


def test_mark_plan_used_refuses_foreign_owner(hw):
    """Занять бронь может только её владелец; ручная бронь без владельца — как раньше."""
    foreign = subprocess.Popen(["sleep", "30"])
    try:
        plan = hw.plan_add("tests", "agent-a")
        record = hw._read_plan(plan["id"])
        record["pid"] = foreign.pid  # живой чужой владелец
        fields = hw._read_stat_fields(foreign.pid)
        assert fields is not None
        record["boot_id"] = hw._boot_id()
        record["pid_start"] = int(fields[hw._STARTTIME_IDX])
        hw._write_json(hw._plan_path(plan["id"]), record)
        assert hw._mark_plan_used(plan["id"]) is False
        assert hw._read_plan(plan["id"])["state"] == "waiting"
        manual = hw.plan_add("tests", "agent-b")  # ручная бронь без владельца
        assert hw._mark_plan_used(manual["id"]) is True
        assert hw._read_plan(manual["id"])["state"] == "used"
    finally:
        foreign.kill()
        foreign.wait(timeout=30)


# --- живость брони и оценка освобождения (замечания проверяющего) ---------------


def test_dead_owner_waiting_plan_leaves_schedule_and_queue(hw, tmp_path, capsys):
    """Ждущая бронь привязана к живости владельца-запуска.

    Владелец оборван в ожидании: бронь пропадает из расписания, не держит
    следующую (живой запуск с более поздней бронью проходит) и повторный
    старт по мёртвой брони отказан.
    """
    holders = [_holder(hw, "tests", index) for index in range(3)]
    dead = hw.plan_add("tests", "agent-dead")
    time.sleep(0.02)
    alive = hw.plan_add("tests", "agent-alive")
    order_file = tmp_path / "order.txt"
    err = open(tmp_path / "err-dead.txt", "wb")
    victim = subprocess.Popen(
        [sys.executable, str(MODULE), "run", "--kind", "tests",
         "--plan", dead["id"], "--",
         "sh", "-c", f"printf D >> {order_file}; sleep 0.3"],
        stdout=subprocess.DEVNULL, stderr=err)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            record = hw._read_plan(dead["id"])
            if record is not None and record.get("pid") is not None:
                break
            time.sleep(0.05)
        else:
            pytest.fail("бронь не привязала владельца-запуска")
        victim.kill()  # владелец умер, ожидая слот
        victim.wait(timeout=30)
        deadline = time.monotonic() + 10
        out = ""
        while time.monotonic() < deadline:
            assert hw.main(["plan"]) == 0
            out = capsys.readouterr().out
            if "agent-dead" not in out:
                break
            time.sleep(0.05)
        assert "agent-dead" not in out, "мёртвая бронь не показывается в расписании"
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.wait(timeout=30)
    runner = subprocess.Popen(
        [sys.executable, str(MODULE), "run", "--kind", "tests",
         "--plan", alive["id"], "--",
         "sh", "-c", f"printf A >> {order_file}"],
        stdout=subprocess.DEVNULL, stderr=open(tmp_path / "err-alive.txt", "wb"))
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and runner.poll() is None \
                and not list(hw._waiters_dir("tests").glob("*.json")):
            time.sleep(0.05)
        assert list(hw._waiters_dir("tests").glob("*.json")), \
            "живой запуск должен ждать слот за живыми держателями"
        holders[0].send_signal(signal.SIGCONT)  # освобождаем слот 0
        holders[0].wait(timeout=30)
        assert runner.wait(timeout=60) == 0, (tmp_path / "err-alive.txt").read_text()
    finally:
        if runner.poll() is None:
            runner.kill()
            runner.wait(timeout=30)
        for proc in holders[1:]:
            proc.send_signal(signal.SIGCONT)
            proc.wait(timeout=30)
    assert order_file.read_text(encoding="utf-8") == "A"
    # повторный старт по мёртвой брони отказан: бронь умерла вместе с владельцем
    assert hw.run_result("tests", ["true"], plan_token=dead["id"])[0] == 2


def test_sync_replaces_plan_whose_owner_died(hw, tmp_path):
    """Мёртвая бронь не держит очередь синхронизации: ключ свободен."""
    tasks = [_native("a")]
    heavy = {"a": {"kind": "tests"}}
    assert _sync(hw, tmp_path, tasks, _facts_rows(["a"], heavy)) == 0
    gone = subprocess.Popen([sys.executable, "c", "pass"])
    gone.wait(timeout=30)
    record = hw._all_plans()[0]
    record["pid"] = gone.pid  # владелец записан и мёртв
    hw._write_json(hw._plan_path(record["id"]), record)
    assert _sync(hw, tmp_path, tasks, _facts_rows(["a"], heavy)) == 0
    assert len(hw._all_plans()) == 2


def test_schedule_without_history_uses_plan_estimate(hw, tmp_path, capsys):
    """Пустая история: время освобождения по заявленной оценке брони."""
    plan = hw.plan_add("tests", "agent-a", estimate_s=600)
    runner = subprocess.Popen(
        [sys.executable, str(MODULE), "run", "--kind", "tests",
         "--plan", plan["id"], "--", "sleep", "2"],
        stdout=subprocess.DEVNULL, stderr=open(tmp_path / "err.txt", "wb"))
    try:
        holder = Path(os.environ["HW_PERMIT_DIR"]) / "tests-0.json"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not holder.exists():
            time.sleep(0.05)
        assert holder.exists(), (tmp_path / "err.txt").read_text()
        assert hw.main(["plan"]) == 0
        out = capsys.readouterr().out
        assert "идёт: tests слот 0" in out
        assert "история" not in out
        assert "по заявленной длительности" not in out
        assert re.search(r"ожидаемо свободен через ~\d+ с \(оценка брони\)", out)
    finally:
        assert runner.wait(timeout=60) == 0, (tmp_path / "err.txt").read_text()


# --- plan sync из фактов очереди --------------------------------------------------


def test_sync_creates_plans_in_rank_order(hw, tmp_path):
    tasks = [_native("b"), _native("a")]
    heavy = {"a": {"kind": "tests", "estimate_s": 600, "gh_requests": 5},
             "b": {"kind": "cpu", "estimate_s": 120}}
    overrides = {"a": {"ready_since": time.time() - 500}}  # старее — выше в ранге
    assert _sync(hw, tmp_path, tasks, _facts_rows(["a", "b"], heavy, overrides)) == 0
    plans = hw._all_plans()
    assert {p["task_id"] for p in plans} == {"a", "b"}
    assert [tid for _, tid in sorted((p["created"], p["task_id"]) for p in plans)] \
        == ["a", "b"]
    first = next(p for p in plans if p["task_id"] == "a")
    assert first["kind"] == "tests" and first["estimate_s"] == 600 \
        and first["gh_requests"] == 5
    # повторный запуск по свежим фактам не плодит дубли
    assert _sync(hw, tmp_path, tasks, _facts_rows(["a", "b"], heavy, overrides)) == 0
    assert len(hw._all_plans()) == 2


def test_sync_explains_missing_resource_facts(hw, capsys):
    assert hw.main(["plan", "sync"]) != 0
    assert "ОТКАЗ" in capsys.readouterr().err


def test_sync_refuses_when_facts_lack_heavy_marker(hw, tmp_path, capsys):
    assert _sync(hw, tmp_path, [_native("a")], _facts_rows(["a"])) == 2
    err = capsys.readouterr().err
    assert "ОТКАЗ" in err and "тяжёл" in err
    assert hw._all_plans() == []


def test_sync_refuses_without_queue_policy(hw, tmp_path, capsys):
    tasks = [{"id": "a", "run_id": "run_x", "status": "ready", "deps": "[]",
              "spec": "{}", "result": None}]
    facts = _facts_rows(["a"], heavy={"a": {"kind": "tests"}})
    assert _sync(hw, tmp_path, tasks, facts) == 2
    assert "ОТКАЗ" in capsys.readouterr().err
    assert hw._all_plans() == []


def test_sync_refuses_stale_facts(hw, tmp_path, capsys):
    facts = _facts_rows(["a"], heavy={"a": {"kind": "tests"}})
    facts["observed_at"] = time.time() - 120
    assert _sync(hw, tmp_path, [_native("a")], facts) == 2
    assert "ОТКАЗ" in capsys.readouterr().err
