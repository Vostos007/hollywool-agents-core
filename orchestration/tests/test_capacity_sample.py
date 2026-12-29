"""Снимок нагрузки хоста (аудит П8/П15): по подложным /proc и /sys, без живой машины.

Снимок читает только счётчики ядра и состояние заданий; командных строк
процессов, окружения и путей с данными в строке быть не должно.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import capacity_report as cr
import capacity_sample as cs

UID = os.getuid()
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)  # 11:00 Paris
PSI = "some avg10=5.90 avg60=6.14 avg300=4.73 total=1\nfull avg10=0.10 avg60=0.20 avg300=0.00 total=2\n"
# Ответ `hw-permit status --safe-json` в том виде, какой печатает cmd_safe_status:
# каждая запись слота несёт record_state, у вида — флаг incomplete.
FAKE_PERMIT_STATUS = {
    "kinds": {
        "tests": {"slots": 3, "held": [
            {"slot": 0, "pid": 11, "process_state": "alive", "record_state": "readable"},
            {"slot": 1, "pid": 12, "process_state": "dead", "record_state": "readable"},
            {"slot": 2, "pid": None, "process_state": "unknown", "record_state": "absent"}],
            "waiting": [], "reservations": [], "incomplete": False},
        "lane": {"slots": 18, "held": [
            {"slot": 0, "pid": 13, "process_state": "unknown", "record_state": "invalid"},
            {"slot": 1, "pid": 14, "process_state": "alive", "record_state": "readable"}],
            "waiting": [{"slot": 0, "pid": 15, "process_state": "alive", "record_state": "readable"}],
            "reservations": [], "incomplete": True},
        "review": {"slots": 6, "held": [], "waiting": [], "reservations": [], "incomplete": False}},
    "resources": {"available_mb": 1, "cmd": "x"}}
FAKE_PERMIT = ("import json,sys\nassert sys.argv[1:] == ['status', '--safe-json']\n"
               "print(json.dumps(%r))\n" % FAKE_PERMIT_STATUS)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def tree(tmp_path):
    """Подложные /proc и /sys; hw-run-jobs.slice и ci-night-shift.service отсутствуют."""
    proc, cg = tmp_path / "proc", tmp_path / "cg"
    for res in ("cpu", "memory", "io"):
        _write(proc / "pressure" / res, PSI)
    _write(proc / "meminfo", "MemTotal:       1000 kB\nMemAvailable:    400 kB\nSwapTotal:      100 kB\n"
                            "SwapFree:        90 kB\nBuffers:          1 kB\n")
    _write(proc / "loadavg", "3.5 2.0 1.0 1/100 5\n")
    worker = cg / "system.slice" / "orca-worker.service"
    for name, value in {"memory.current": "1000", "memory.high": "2000", "memory.max": "3000",
                        "memory.events": "low 0\nhigh 4\nmax 1\noom 0\noom_kill 0\noom_group_kill 0\n",
                        "cpu.stat": "usage_usec 5000\nuser_usec 1\nsystem_usec 1\nnr_periods 1\nnr_throttled 0\nthrottled_usec 0\n"}.items():
        _write(worker / name, value)
    runner = cg / "user.slice" / f"user-{UID}.slice" / f"user@{UID}.service" / "app.slice" / "github-runner.service"
    for name, value in {"memory.current": "50", "memory.high": "max", "memory.max": "2048",
                        "memory.events": "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\noom_group_kill 0\n",
                        "cpu.stat": "usage_usec 10\n"}.items():
        _write(runner / name, value)
    # hw-run-jobs.slice без своего файла, в hw.slice/hw-run.slice — как на хосте
    jobs_slice = (cg / "user.slice" / f"user-{UID}.slice" / f"user@{UID}.service"
                  / "hw.slice" / "hw-run.slice" / "hw-run-jobs.slice")
    for name, value in {"memory.current": "7", "memory.high": "200", "memory.max": "300",
                        "memory.events": "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\noom_group_kill 0\n",
                        "cpu.stat": "usage_usec 3\n"}.items():
        _write(jobs_slice / name, value)
    (jobs_slice / "hw-run-1-2.scope").mkdir(parents=True)
    (jobs_slice / "hw-run-3-4.scope").mkdir(parents=True)
    # раннер CI во вложенном срезе system.slice/system-hwci.slice — как на хосте
    nested = cg / "system.slice" / "system-hwci.slice" / "github-runner-agents.service"
    for name, value in {"memory.current": "20", "memory.high": "max", "memory.max": "4096",
                        "memory.events": "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\noom_group_kill 0\n",
                        "cpu.stat": "usage_usec 10\n"}.items():
        _write(nested / name, value)
    jobs = tmp_path / "jobs"
    _write(jobs / "job-a" / "status.json", json.dumps({"state": "running", "prompt": "SECRET-PROMPT"}))
    _write(jobs / "job-b" / "status.json", json.dumps({"state": "done"}))
    _write(jobs / "job-c" / "status.json", "{broken")
    (jobs / "job-d" / "request.json").parent.mkdir(parents=True)  # готовится: status.json ещё нет
    permit = tmp_path / "fake_permit.py"
    permit.write_text(FAKE_PERMIT, encoding="utf-8")
    return {
        "proc": proc, "cgroup_root": cg, "jobs_root": jobs, "permit_script": permit, "tmp": tmp_path,
        "user_slice": cg / "user.slice" / f"user-{UID}.slice" / f"user@{UID}.service",
    }


def _take(tree, **kw):
    paths = {"proc": tree["proc"], "cgroup_root": tree["cgroup_root"], "user_slice": tree["user_slice"],
             "jobs_root": tree["jobs_root"], "permit_script": tree["permit_script"], "now": NOW, "nproc": 16}
    return cs.take_sample(**{**paths, **kw})


def test_sample_fields_and_privacy(tree):
    line = _take(tree)
    text = json.dumps(line, ensure_ascii=False)
    assert line["schema"] == 3  # 3: hw_permit — «записей удержания видно», без занятости
    assert line["ts_utc"] == "2026-11-30T10:00:00Z"
    assert line["ts_paris"] == "2026-11-30T11:00:00+01:00"
    assert line["paris_hour"] == 11
    assert line["psi"]["cpu"]["some"] == {"avg10": 5.9, "avg60": 6.14}
    assert line["psi"]["cpu"]["full"] == {"avg10": 0.1, "avg60": 0.2}
    assert line["psi"]["memory"]["some"]["avg10"] == 5.9
    assert line["psi"]["io"]["full"]["avg60"] == 0.2
    assert line["mem"] == {"available_kib": 400, "swap_total_kib": 100, "swap_free_kib": 90}
    assert line["loadavg"] == [3.5, 2.0, 1.0]
    assert line["nproc"] == 16
    worker = line["groups"]["orca-worker.service"]
    assert worker["present"] is True
    assert (worker["memory_current"], worker["memory_high"], worker["memory_max"]) == (1000, 2000, 3000)
    assert (worker["memory_events_high"], worker["memory_events_max"], worker["cpu_usage_usec"]) == (4, 1, 5000)
    assert worker["d_memory_events_high"] is None and worker["d_cpu_usage_usec"] is None  # первый снимок
    runner = line["groups"]["github-runner.service"]
    assert runner["memory_high"] is None and runner["memory_max"] == 2048  # «max» = без предела
    assert line["groups"]["hw-run-jobs.slice"]["memory_current"] == 7
    assert line["groups"]["github-runner-agents.service"]["memory_max"] == 4096  # вложенный срез
    assert line["groups"]["ci-night-shift.service"] is None  # отсутствует — null, не ошибка
    assert line["hw_run"] == {"jobs_running": 0, "jobs_unreadable": 1, "scopes": 2, "jobs_stale": 0}  # job-a без pid
    # сколько записей удержания hw-permit видно (readable, живой держатель или мёртвый) — не занятость;
    # флаг incomplete — как есть, reason — только для неразбираемого списка
    assert line["hw_permit"] == {"tests": {"records_readable": 2, "incomplete": False, "reason": None},
                                 "lane": {"records_readable": 1, "incomplete": True, "reason": None},
                                 "review": {"records_readable": 0, "incomplete": False, "reason": None}, "waiting": 1}
    assert "occupied" not in text
    assert line["cpu_sec"] < 1.0
    for forbidden in ("SECRET-PROMPT", "prompt", "cmd", str(tree["tmp"]), "/proc/", "/sys/", "workdir"):
        assert forbidden not in text


def test_deltas_against_previous_sample(tree):
    first = _take(tree)
    _write(tree["cgroup_root"] / "system.slice" / "orca-worker.service" / "memory.events",
           "low 0\nhigh 9\nmax 1\noom 0\noom_kill 0\noom_group_kill 0\n")
    _write(tree["cgroup_root"] / "system.slice" / "orca-worker.service" / "cpu.stat",
           cs.CPU_STAT_KEYS[0] + " 7500\n")
    second = _take(tree, prev=first)
    worker = second["groups"]["orca-worker.service"]
    assert worker["inode"] == first["groups"]["orca-worker.service"]["inode"]  # тот же каталог cgroup
    assert worker["d_memory_events_high"] == 5 and worker["d_memory_events_max"] == 0
    assert worker["d_cpu_usage_usec"] == 2500
    # счётчик уменьшился (группу пересоздали) — разница неизвестна, а не отрицательная
    _write(tree["cgroup_root"] / "system.slice" / "orca-worker.service" / "cpu.stat", "usage_usec 1\n")
    assert _take(tree, prev=second)["groups"]["orca-worker.service"]["d_cpu_usage_usec"] is None
    # группа была в прошлом снимке: разница 0 — честный ноль, а не null
    assert second["groups"]["github-runner.service"]["d_cpu_usage_usec"] == 0
    # в прошлом снимке группы не было — разница неизвестна
    orphan = dict(first); orphan["groups"] = {}
    assert _take(tree, prev=orphan)["groups"]["github-runner.service"]["d_cpu_usage_usec"] is None


def test_permit_unavailable_is_null_not_error(tree):
    line = _take(tree, permit_script=tree["proc"] / "nope.py")
    assert line["hw_permit"] is None
    slow = tree["permit_script"]
    slow.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    line = _take(tree, permit_script=slow, permit_timeout_s=0.3)
    assert line["hw_permit"] is None


def test_jobs_root_missing_is_zero_running(tree):
    line = _take(tree, jobs_root=tree["proc"] / "no-jobs")
    assert line["hw_run"] == {"jobs_running": 0, "jobs_unreadable": 0, "scopes": 2, "jobs_stale": 0}


def test_unreadable_proc_files_are_null(tree):
    (tree["proc"] / "pressure" / "io").unlink()
    (tree["proc"] / "meminfo").write_text("garbage\n", encoding="utf-8")
    line = _take(tree)
    assert line["psi"]["io"] is None
    assert line["mem"]["available_kib"] is None and line["mem"]["swap_total_kib"] is None


def test_append_and_previous_sample(tmp_path):
    state = tmp_path / "state"
    first = {**_sample(NOW), "hw_permit": {"tests": 0}}
    path = cs.append_sample(first, state_dir=state, now=NOW)
    assert path.name == "samples-20261130.jsonl"
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[0])["ts_paris"] == first["ts_paris"]
    assert cs.previous_sample(state, now=NOW)["ts_utc"] == first["ts_utc"]
    # вчерашний файл тоже источник прошлого снимка; битый хвост пропускается
    path.write_text(path.read_text(encoding="utf-8") + "{broken\n", encoding="utf-8")
    assert cs.previous_sample(state, now=NOW)["ts_utc"] == first["ts_utc"]
    assert cs.previous_sample(tmp_path / "empty", now=NOW) is None


def _sample(now: datetime) -> dict:
    return {"schema": 1, "ts_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ts_paris": now.isoformat(), "paris_hour": now.hour}


def test_rotation_keeps_35_days(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    names = [f"samples-{(NOW - timedelta(days=d)).strftime('%Y%m%d')}.jsonl" for d in range(40)]
    for name in names + ["last.json", "samples-2026113.jsonl"]:
        (state / name).write_text("{}\n", encoding="utf-8")
    removed = cs.rotate(state_dir=state, now=NOW)
    assert sorted(removed) == sorted(names[35:])  # 0..34 остаются (35 файлов с сегодняшним), старее — нет
    assert (state / "last.json").exists() and (state / "samples-2026113.jsonl").exists()
    assert cs.rotate(state_dir=state, now=NOW) == []
    assert cs.rotate(state_dir=tmp_path / "absent", now=NOW) == []


def test_main_writes_one_line_and_reports_path(tmp_path, tree, capsys):
    state = tmp_path / "state"
    code = cs.main(["--state-dir", str(state)], now=NOW, proc=tree["proc"], cgroup_root=tree["cgroup_root"],
                   user_slice=tree["user_slice"], jobs_root=tree["jobs_root"], permit_script=tree["permit_script"])
    assert code == 0
    path = state / "samples-20261130.jsonl"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    assert str(path) in capsys.readouterr().out


def test_real_host_sample_is_cheap_and_private(capsys):
    """Живая машина: только чтение; проверяет бюджет CPU и отсутствие лишнего в строке."""
    if not Path("/proc/pressure/cpu").exists():
        pytest.skip("нет PSI на этой машине")
    line = cs.take_sample()
    assert line["cpu_sec"] < 1.0
    text = json.dumps(line, ensure_ascii=False)
    assert "/proc/" not in text and "/sys/" not in text and str(Path.home()) not in text
    assert set(line["groups"]) == set(cs.GROUPS)
    assert line["groups"]["orca-worker.service"] is None or line["groups"]["orca-worker.service"]["present"]


# --- раунд 2 ревью Codex (ff92ed56) ------------------------------------------------


def _paths(tree, state, wait=0.2):
    return (["--state-dir", str(state), "--lock-wait", str(wait)],
            {"now": NOW, "proc": tree["proc"], "cgroup_root": tree["cgroup_root"],
             "user_slice": tree["user_slice"], "jobs_root": tree["jobs_root"],
             "permit_script": tree["permit_script"]})


def test_second_run_waits_for_lock_then_leaves_without_writing(tree, capsys):
    """П1: чтение прошлого снимка, сбор и дописывание — под одним замком каталога состояния."""
    state = tree["tmp"] / "state"
    state.mkdir()
    argv, kw = _paths(tree, state)
    with cs.StateLock(state / cs.LOCK_NAME) as held:
        assert held.acquire(0) is True
        started = time.monotonic()
        assert cs.main(argv, **kw) == cs.EXIT_LOCKED
        assert time.monotonic() - started >= 0.2  # ждал, а не ушёл сразу
        err = capsys.readouterr()
        assert "замок" in err.err and "без записи" in err.err and err.out == ""
        assert not (state / "samples-20261130.jsonl").exists()
    # замок отпущен — следующий запуск пишет одну строку
    assert cs.main(argv, **kw) == 0
    assert len((state / "samples-20261130.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_group_recreated_other_inode_nulls_all_deltas(tree, monkeypatch):
    """П2: тот же путь, другой inode, значения больше — разницы всей группы null."""
    first = _take(tree)
    _write(tree["cgroup_root"] / "system.slice" / "orca-worker.service" / "memory.events",
           "low 0\nhigh 9\nmax 2\noom 0\noom_kill 0\noom_group_kill 0\n")
    _write(tree["cgroup_root"] / "system.slice" / "orca-worker.service" / "cpu.stat", "usage_usec 7500\n")
    monkeypatch.setattr(cs, "_dir_inode", _inode_by_name("orca-worker.service", 102))
    worker = _take(tree, prev=first)["groups"]["orca-worker.service"]
    assert (worker["memory_events_high"], worker["memory_events_max"], worker["cpu_usage_usec"]) == (9, 2, 7500)
    assert worker["inode"] == 102
    assert {k: worker[k] for k in ("d_memory_events_high", "d_memory_events_max", "d_cpu_usage_usec")} == {
        "d_memory_events_high": None, "d_memory_events_max": None, "d_cpu_usage_usec": None}
    # один счётчик уменьшился при том же inode — группа сброшена, вся группа null, а не «часть известна»
    same = dict(first["groups"]["orca-worker.service"], inode=102)
    _write(tree["cgroup_root"] / "system.slice" / "orca-worker.service" / "memory.events",
           "low 0\nhigh 3\nmax 1\noom 0\noom_kill 0\noom_group_kill 0\n")
    worker = _take(tree, prev={"groups": {"orca-worker.service": same}})["groups"]["orca-worker.service"]
    assert worker["d_memory_events_high"] is None and worker["d_cpu_usage_usec"] is None


def _inode_by_name(suffix: str, inode: int):
    """Подмена inode каталога группы: по пути открытого каталога за дескриптором."""
    def fake(fd: int) -> int | None:
        return inode if os.readlink(f"/proc/self/fd/{fd}").endswith(suffix) else None
    return fake


def test_torn_tail_is_skipped_and_repaired_on_append(tmp_path):
    """П3: оборванная запись (без перевода строки, с половиной UTF-8 символа) — не строка и не сбой."""
    state = tmp_path / "state"
    first = {**_sample(NOW), "note": "целый"}
    path = cs.append_sample(first, state_dir=state, now=NOW)
    with open(path, "ab") as handle:
        handle.write(b'{"ts_utc": "2026-11-30T10:05:00Z", "ts_paris": "2026-11-30T11:05:00+\xe9')
    assert cs.previous_sample(state, now=NOW)["note"] == "целый"
    second = {**_sample(NOW + timedelta(minutes=5)), "note": "второй"}
    cs.append_sample(second, state_dir=state, now=NOW)
    raw = path.read_bytes()
    assert raw.endswith(b"\n") and raw.count(b"\n") == 3
    lines = raw.split(b"\n")[:-1]
    assert json.loads(lines[0])["note"] == "целый" and json.loads(lines[2])["note"] == "второй"
    assert lines[1].endswith(b"+\xe9")  # битый хвост не переписан, только отделён переводом строки
    assert cs.previous_sample(state, now=NOW)["note"] == "второй"
    # битый хвост без перевода строки — не строка
    (state / "samples-20261129.jsonl").write_bytes(b'{"ts_utc": "2026-11-29T10:00')
    assert cs.previous_sample(state, now=NOW - timedelta(days=1)) is None


def test_valid_record_without_newline_is_line_and_delta_base(tree):
    """Раунд 3, П2: целый JSON без перевода строки — строка; следующая разница считается от неё,
    и одна пара интервалов не попадает в отчёт дважды."""
    state = tree["tmp"] / "state"
    worker = tree["cgroup_root"] / "system.slice" / "orca-worker.service"
    argv, kw = _paths(tree, state)
    cpu = lambda value: _write(worker / "cpu.stat", f"usage_usec {value}\n")
    run = lambda minute: cs.main(argv, **{**kw, "now": NOW + timedelta(minutes=minute)})
    assert run(0) == 0
    cpu(6000)
    assert run(5) == 0
    path = state / "samples-20261130.jsonl"
    raw = path.read_bytes()
    assert raw.count(b"\n") == 2
    path.write_bytes(raw[:-1])  # перевод строки второй записи потерян
    assert cs.previous_sample(state, NOW)["ts_utc"] == "2026-11-30T10:05:00Z"  # она и есть прошлое
    cpu(7500)
    assert run(10) == 0
    lines = path.read_bytes().split(b"\n")[:-1]
    assert len(lines) == 3
    assert [json.loads(line)["groups"]["orca-worker.service"]["d_cpu_usage_usec"] for line in lines] == [None, 1000, 1500]
    window = cr.load_samples(state, days=1, now=NOW)
    assert (window.count, window.broken) == (3, 0)
    deltas = [s["groups"]["orca-worker.service"]["d_cpu_usage_usec"] for s in window.samples]
    assert deltas == [None, 1000, 1500] and sum(d for d in deltas if d is not None) == 2500 == 7500 - 5000
    # невалидный хвост: после ремонта отчёт его пропускает, база разниц — последняя валидная строка
    with open(path, "ab") as handle:
        handle.write(b'{"ts_utc": "2026-11-30T10:15:00Z", "ts_pari')
    cpu(9000)
    assert run(15) == 0
    lines = path.read_bytes().split(b"\n")[:-1]
    assert len(lines) == 5 and json.loads(lines[-1])["groups"]["orca-worker.service"]["d_cpu_usage_usec"] == 1500
    window = cr.load_samples(state, days=1, now=NOW)
    assert (window.count, window.broken) == (4, 1)
    deltas = [s["groups"]["orca-worker.service"]["d_cpu_usage_usec"] for s in window.samples]
    assert deltas == [None, 1000, 1500, 1500] and sum(d for d in deltas if d is not None) == 4000 == 9000 - 5000


def _live_job(jobs: Path, name: str, proc: Path, state: str = "running", **override) -> dict:
    """status.json живого задания: pid этого процесса и его время старта — как пишет hw_run."""
    me = os.getpid()
    status = {"state": state, **override}
    pid_key, start_key = {"running": ("pid", "pid_start"), "starting": ("runner_pid", "runner_start")}[state]
    status.setdefault(pid_key, me)
    status.setdefault(start_key, cs._start_ticks(proc, me))
    _write(jobs / name / "status.json", json.dumps(status))
    return status


def test_jobs_count_only_live_pid_with_same_start(tree):
    """П4: running/starting живые только при живом pid с тем же временем старта (как hw_run)."""
    jobs, proc = tree["jobs_root"], Path("/proc")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    live = _live_job(jobs, "job-live", proc)
    _live_job(jobs, "job-reused-pid", proc, pid_start=live["pid_start"] + 1)  # pid занят другим процессом
    _live_job(jobs, "job-starting", proc, state="starting")
    _live_job(jobs, "job-starting-other", proc, state="starting", runner_start=live["pid_start"] + 1)
    _write(jobs / "job-dead" / "status.json", json.dumps({"state": "running", "pid": dead.pid, "pid_start": -1}))
    _write(jobs / "job-starting-dead" / "status.json",
           json.dumps({"state": "starting", "runner_pid": dead.pid, "runner_start": -1}))
    _write(jobs / "job-done" / "status.json", json.dumps(live | {"state": "done"}))
    _write(jobs / "job-no-pid" / "status.json", json.dumps({"state": "running"}))
    hw_run = _take(tree, jobs_root=jobs, proc=proc)["hw_run"]
    assert hw_run == {"jobs_running": 2, "jobs_unreadable": 1, "scopes": 2, "jobs_stale": 0}


def test_jobs_root_honours_hw_run_jobs(tree, monkeypatch):
    jobs = tree["tmp"] / "elsewhere"
    _live_job(jobs, "job-x", Path("/proc"))
    monkeypatch.setenv("HW_RUN_JOBS", str(jobs))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    assert cs._jobs_root() == jobs
    line = cs.take_sample(now=NOW, proc=Path("/proc"), cgroup_root=tree["cgroup_root"], user_slice=tree["user_slice"],
                          permit_script=tree["proc"] / "nope.py", nproc=1)  # jobs_root не передан — из HW_RUN_JOBS
    assert line["hw_run"]["jobs_running"] == 1
    monkeypatch.delenv("HW_RUN_JOBS")
    assert cs._jobs_root() == Path.home() / ".local" / "state" / "hw-run" / "jobs"


def test_stale_job_dirs_are_not_read(tree, monkeypatch):
    """П8: история заданий не перечитывается — каталог старше срока пропускается без чтения status.json."""
    jobs, proc = tree["jobs_root"], Path("/proc")
    _live_job(jobs, "job-live", proc)
    old = time.time() - (cs.JOB_ACTIVE_TTL_S + 3600)
    os.utime(jobs / "job-live", (old, old))
    read, seen = cs._read, []
    monkeypatch.setattr(cs, "_read", lambda path, *a, **kw: (seen.append(Path(path)), read(path, *a, **kw))[1])
    hw_run = cs._hw_run(jobs, tree["cgroup_root"], tree["user_slice"], proc=proc)
    assert hw_run["jobs_running"] == 0 and hw_run["jobs_stale"] == 1
    assert jobs / "job-live" / "status.json" not in seen and jobs / "job-a" / "status.json" in seen
    os.utime(jobs / "job-live", None)  # снова свежий — читается и считается
    assert cs._hw_run(jobs, tree["cgroup_root"], tree["user_slice"], proc=proc)["jobs_running"] == 1


def test_permit_shows_readable_records_and_never_claims_occupancy(tree):
    """Раунд 3, П1: «записей удержания видно», не занятость. safe-json почти всегда incomplete,
    читаемая запись может пережить держателя — поля occupied в строке нет."""
    script = tree["permit_script"]
    for kinds, expected in (
            # как живой hw-permit 27.11: одна читаемая запись, incomplete
            ("{'tests': {'slots': 3, 'held': [{'record_state': 'readable'}], 'incomplete': True}}",
             {"records_readable": 1, "incomplete": True, "reason": None}),
            ("{'tests': {'slots': 3, 'held': [], 'incomplete': False}}",
             {"records_readable": 0, "incomplete": False, "reason": None}),
            # invalid/unreadable записи не читаемы, но список разобран — число известно
            ("{'tests': {'slots': 3, 'held': [{'record_state': 'readable'}, {'record_state': 'invalid'},"
             " {'record_state': 'unreadable'}, {'record_state': 'absent'}], 'incomplete': False}}",
             {"records_readable": 1, "incomplete": False, "reason": None}),
            ("{'tests': {'slots': 3, 'held': [{'record_state': 'readable'}]}}",  # старый hw-permit без флага
             {"records_readable": 1, "incomplete": None, "reason": None}),
            ("{'tests': {'slots': 3, 'held': [{'record_state': 'readable'}], 'incomplete': 'yes'}}",
             {"records_readable": 1, "incomplete": None, "reason": None}),
            ("{'tests': {'slots': 3, 'held': 'x', 'incomplete': True}}",
             {"records_readable": None, "incomplete": True, "reason": "unreadable"}),
            ("{'tests': {'slots': 3, 'held': [{'record_state': 'readable'}, 5], 'incomplete': False}}",
             {"records_readable": None, "incomplete": False, "reason": "unreadable"}),
            ("{'tests': {'slots': 3}}", {"records_readable": None, "incomplete": None, "reason": "unreadable"})):
        script.write_text("import json\nprint(json.dumps({'kinds': %s}))\n" % kinds, encoding="utf-8")
        out = cs._hw_permit(script)
        assert out["tests"] == expected, kinds
        assert out["review"] == {"records_readable": None, "incomplete": None, "reason": "missing"}
        assert "occupied" not in json.dumps(out), kinds
    # «занятость» — только в отрицании («не занятость»); «занят/занятых» и occupied в текстах нет
    for doc in (cs.__doc__, cs._permit_kind.__doc__, cs._hw_permit.__doc__):
        assert "записей удержания видно" in doc and re.search(r"занят(?!ость)|occupi", doc, re.I) is None
    assert re.search(r"занят(?!ость)|occupi|hw.permit", cr.__doc__, re.I) is None
    assert "hw_permit" not in cr.build_report(cr.Window([], 0, 0))


def test_rotation_removes_only_regular_sample_files(tmp_path):
    """П7: ссылка и FIFO с именем снимка не удаляются."""
    state = tmp_path / "state"
    state.mkdir()
    name = lambda days: "samples-%s.jsonl" % (NOW - timedelta(days=days)).strftime("%Y%m%d")
    target = tmp_path / "target.jsonl"
    target.write_text("keep", encoding="utf-8")
    os.mkfifo(state / name(40))
    os.symlink(target, state / name(41))
    (state / name(42)).write_text("{}\n", encoding="utf-8")
    assert cs.rotate(state_dir=state, now=NOW) == [name(42)]
    assert stat.S_ISFIFO(os.lstat(state / name(40)).st_mode)
    assert os.path.islink(state / name(41)) and target.read_text(encoding="utf-8") == "keep"


def test_cpu_includes_permit_child(tree):
    """П8: процессорное время всего запуска — сам сэмплер плюс дочерний hw-permit."""
    burn = tree["tmp"] / "burn_permit.py"
    burn.write_text(
        "import json, sys, time\n"
        "assert sys.argv[1:] == ['status', '--safe-json']\n"
        "t = time.process_time()\n"
        "while time.process_time() - t < 0.3:\n"
        "    pass\n"
        "print(json.dumps({'kinds': {k: {'held': [], 'incomplete': False} for k in ('tests', 'lane', 'review')}}))\n",
        encoding="utf-8")
    line = _take(tree, permit_script=burn)
    assert line["hw_permit"]["tests"] == {"records_readable": 0, "incomplete": False, "reason": None}
    assert line["cpu_sec"] >= 0.3


def test_group_swapped_between_reads_has_no_deltas(tree, monkeypatch):
    """Раунд 3, П3: счётчики читаются из одного каталога (по дескриптору); подменённый по пути
    между чтениями каталог — значения из открытого, разниц нет."""
    first = _take(tree)
    worker = tree["cgroup_root"] / "system.slice" / "orca-worker.service"
    _write(worker / "cpu.stat", "usage_usec 6000\n")
    read_at, swapped = cs._read_at, []
    name = lambda fd: Path(os.readlink(f"/proc/self/fd/{fd}"))

    def swapping(fd: int, filename: str):
        value = read_at(fd, filename)
        if not swapped and name(fd) == worker:
            swapped.append(filename)
            shutil.copytree(worker, worker.with_name("copy.service"))  # новый каталог с теми же файлами
            worker.rename(worker.with_name("moved.service"))
            worker.with_name("copy.service").rename(worker)
        return value

    monkeypatch.setattr(cs, "_read_at", swapping, raising=False)
    out = _take(tree, prev=first)["groups"]["orca-worker.service"]
    assert swapped
    assert out["cpu_usage_usec"] == 6000 and out["memory_current"] == 1000  # из одного каталога
    assert out["inode"] == first["groups"]["orca-worker.service"]["inode"]  # и это тот каталог открыт
    assert {k: out[k] for k in ("d_memory_events_high", "d_memory_events_max", "d_cpu_usage_usec")} == {
        "d_memory_events_high": None, "d_memory_events_max": None, "d_cpu_usage_usec": None}
    shutil.rmtree(worker)
    worker.with_name("moved.service").rename(worker)  # исходный каталог на месте
    out = _take(tree, prev=first)["groups"]["orca-worker.service"]
    assert out["d_cpu_usage_usec"] == 1000 and out["d_memory_events_high"] == 0


def test_rotation_skips_wrong_dates_and_inexact_names(tmp_path):
    """Раунд 3, П4: имя — точно (fullmatch, без $ перед переводом строки), неверная дата — пропуск, не падение."""
    state = tmp_path / "state"
    state.mkdir()
    day = lambda days: "samples-%s.jsonl" % (NOW - timedelta(days=days)).strftime("%Y%m%d")
    odd = ["samples-20260230.jsonl", "samples-20261301.jsonl", "samples-99999999.jsonl",
           day(40) + "\n", "samples-20251130.jsonl\n", "samples-20251130.jsonl.x", "samples-２0251130.jsonl"]
    for name in odd + [day(5), day(40)]:
        (state / name).write_text("{}\n", encoding="utf-8")
    assert cs.rotate(state_dir=state, now=NOW) == [day(40)]
    assert all((state / name).exists() for name in odd)


def test_job_with_non_string_state_is_unreadable_not_exception(tree):
    """Раунд 3, П5: state не строка — запись нечитаемая, а не исключение."""
    jobs, proc = tree["jobs_root"], Path("/proc")
    me = os.getpid()
    for i, state in enumerate((["running"], {"state": "running"}, 5, None, True)):
        _write(jobs / f"job-x{i}" / "status.json",
               json.dumps({"state": state, "pid": me, "pid_start": cs._start_ticks(proc, me)}))
    hw_run = _take(tree, jobs_root=jobs, proc=proc)["hw_run"]
    assert hw_run == {"jobs_running": 0, "jobs_unreadable": 6, "scopes": 2, "jobs_stale": 0}  # + битый job-c


def test_zombie_pid_is_not_a_live_job(tree):
    """Раунд 3, П5: зомби (Z в /proc/PID/stat) — не живой, как pid_alive в hw_run."""
    proc = Path("/proc")
    if not (proc / "self" / "stat").exists():
        pytest.skip("нет /proc")
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    try:
        deadline = time.monotonic() + 5
        while (proc / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()[:1] != [b"Z"]:
            assert time.monotonic() < deadline, "дочерний процесс не стал зомби"
            time.sleep(0.01)
        jobs = tree["tmp"] / "jobs"
        _live_job(jobs, "job-zombie", proc, pid=pid, pid_start=cs._start_ticks(proc, pid))
        assert cs._process_alive(proc, pid, cs._start_ticks(proc, pid)) is False  # Z — не живой
        assert cs._hw_run(jobs, tree["cgroup_root"], tree["user_slice"], proc=proc)["jobs_running"] == 0
    finally:
        os.waitpid(pid, 0)


def test_base_skips_tails_the_report_would_reject(tmp_path):
    """Ревью r3: хвост {} или с groups не словарём — не база разниц и не падение;
    база — последняя строка, которую примет отчёт."""
    good = {"ts_utc": "2026-11-27T08:00:00Z", "groups": {"g": {"inode": 1}}}
    for tail in ("{}", '{"groups":null}', '{"ts_utc":"x","groups":[]}', '{"ts_utc":"x","groups":{}}',
                 '{"ts_utc":"2026-11-27T09:00:00Z","groups":[]}'):
        text = json.dumps(good) + "\n" + tail
        assert cs._last_sample(text) == good, tail


def test_append_refuses_fifo_named_like_series(tmp_path):
    """Ревью r3: FIFO с именем сегодняшнего файла — ошибка, а не тихий код 0 без записи."""
    now = datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc)
    state = tmp_path / "state"
    state.mkdir()
    path = cs._file(state, now)
    os.mkfifo(path)
    try:
        cs.append_sample({"ts_utc": "2026-11-27T08:00:00Z", "groups": {}}, state, now)
    except OSError as exc:
        assert "не обычный" in str(exc)
    else:
        raise AssertionError("запись в FIFO не отказала")


def test_read_closes_descriptor_of_non_regular_file(tmp_path):
    """Ревью r3: _read на FIFO и каталоге не оставляет открытых дескрипторов."""
    fifo = tmp_path / "status.json"
    os.mkfifo(fifo)
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(50):
        assert cs._read(fifo) is None
        assert cs._read(tmp_path) is None
    assert len(os.listdir("/proc/self/fd")) == before


def test_unit_runs_from_release_folder_not_session_checkout():
    """Юнит берёт сборщик из папки выпуска main-tools: общий чекаут сессий бывает не на main."""
    unit = (REPO / "orchestration" / "systemd-user" / "hw-capacity-sample.service").read_text(encoding="utf-8")
    starts = [ln for ln in unit.splitlines() if ln.startswith("ExecStart=")]
    assert starts == ["ExecStart=/usr/bin/python3 %h/Dev/hollywool-agents-main-tools/orchestration/capacity_sample.py"]
    assert "OnSuccess=hw-capacity-ramp.service" in unit
    assert "OnFailure=hw-capacity-ramp.service" in unit


def test_extended_telemetry_fields_for_autonomous_ramp(tree):
    """P0 телеметрия: oom_kill, cpu throttling, per-cgroup PSI, vmstat, boot_id, user_slice ancestor, jobs_detail."""
    _write(tree["proc"] / "vmstat", "nr_free_pages 10\npswpin 12\npswpout 34\n")
    _write(tree["proc"] / "sys" / "kernel" / "random" / "boot_id", "11111111-2222-3333-4444-555555555555\n")
    worker = tree["cgroup_root"] / "system.slice" / "orca-worker.service"
    _write(worker / "cpu.pressure", PSI)
    _write(worker / "memory.pressure", PSI)
    anc = tree["cgroup_root"] / "user.slice" / f"user-{UID}.slice"
    for name, val in {
        "memory.current": "1000", "memory.high": "4000", "memory.max": "5000",
        "memory.events": "low 0\nhigh 2\nmax 0\noom 0\noom_kill 0\n",
        "cpu.stat": "usage_usec 100\nnr_throttled 3\nthrottled_usec 50\n",
    }.items():
        _write(anc / name, val)

    first = _take(tree)
    assert first["schema"] == 3
    assert first["boot_id"] == "11111111-2222-3333-4444-555555555555"
    assert first["vmstat"] == {"pswpin": 12, "pswpout": 34, "d_pswpin": None, "d_pswpout": None}
    assert first["groups"]["orca-worker.service"]["memory_events_oom_kill"] == 0
    assert first["groups"]["orca-worker.service"]["cpu_nr_throttled"] == 0
    assert first["groups"]["orca-worker.service"]["psi"]["cpu"]["some"]["avg60"] == 6.14
    assert first["ancestors"]["user_slice"]["memory_high"] == 4000
    assert first["jobs_detail"] == {"running": 0, "starting": 0}

    _write(tree["proc"] / "vmstat", "pswpin 15\npswpout 40\n")
    _write(worker / "memory.events", "low 0\nhigh 4\nmax 1\noom 1\noom_kill 1\n")
    _write(worker / "cpu.stat", "usage_usec 6000\nnr_throttled 2\nthrottled_usec 900\n")
    second = _take(tree, prev=first)
    assert second["vmstat"]["d_pswpin"] == 3 and second["vmstat"]["d_pswpout"] == 6
    assert second["groups"]["orca-worker.service"]["d_memory_events_oom_kill"] == 1
    assert second["groups"]["orca-worker.service"]["d_cpu_nr_throttled"] == 2
    assert second["groups"]["orca-worker.service"]["d_cpu_throttled_usec"] == 900
    assert second["ancestors"]["user_slice"]["d_memory_events_high"] == 0
