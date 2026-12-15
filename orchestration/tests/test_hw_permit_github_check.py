"""Сверка держателей CI-слотов с GitHub (status --github-check) — только сигнал.

Инцидент 12.12.2026: прогон storefront 10000000001 (попытка 1) завершился failure,
а процесс-держатель слота tests остался жив и держал место. Сверка обязана
показать mismatch (человеческий вывод — строка ВНИМАНИЕ под строкой слота),
ничего не убивать и не чистить, ходить в сеть только по флагу и только через gh.
Слоты изолируются подложным каталогом HW_PERMIT_DIR, gh — фальшивым
исполняемым файлом в PATH во временном каталоге (пишет файл-след вызовов).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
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
    # Локальные сценарии слотов: CI-окружение не наследуется (как test_hw_permit.py).
    for key in ("GITHUB_ACTIONS", "GITHUB_REPOSITORY", "GITHUB_RUN_ID",
                "GITHUB_RUN_ATTEMPT", "HW_PERMIT_PRIORITY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    # Синтетический cgroup: resources() в cmd_status читает предсказуемые файлы.
    root = tmp_path / "cgroup"
    leaf = root / "synthetic.scope"
    leaf.mkdir(parents=True)
    for name, value in (("high", "max"), ("max", "max"), ("current", "0")):
        (leaf / f"memory.{name}").write_text(value)
    proc = tmp_path / "membership"
    proc.write_text("0::/synthetic.scope\n")
    monkeypatch.setenv("HW_PERMIT_CGROUP_ROOT", str(root))
    monkeypatch.setenv("HW_PERMIT_PROC_CGROUP", str(proc))
    monkeypatch.delenv("HW_PERMIT_HELD", raising=False)
    monkeypatch.setenv("HW_PERMIT_SLOTS_TESTS", "3")
    monkeypatch.setenv("HW_PERMIT_SLOTS_LANES", "12")
    monkeypatch.setenv("HW_PERMIT_SLOTS_REVIEW", "6")
    monkeypatch.setenv("HW_PERMIT_MIN_MEM_MB", "1")
    monkeypatch.setenv("HW_PERMIT_MAX_LOAD_PER_CORE", "10000")
    return _load()


# Фальшивый gh: каждый вызов пишет строку в gh-trace.log, ответ берётся из
# gh-response.json (routes — по подстроке URL, default — для всего остального).
GH_FAKE = """#!/usr/bin/env python3
import json, os, sys

here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "gh-trace.log"), "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
try:
    with open(os.path.join(here, "gh-response.json"), encoding="utf-8") as f:
        cfg = json.load(f)
except Exception:
    cfg = {}
resp = cfg.get("default", {})
url = sys.argv[-1] if len(sys.argv) > 2 else ""
for key, value in cfg.get("routes", {}).items():
    if key in url:
        resp = value
        break
if resp.get("exit"):
    sys.stderr.write("boom\\n")
    sys.exit(resp["exit"])
out = resp.get("raw")
if out is None:
    out = json.dumps(resp.get("json", {}))
sys.stdout.write(out + "\\n")
"""


class _FakeGh:
    """Фальшивый gh из PATH: след вызовов + настраиваемый ответ."""

    def __init__(self, bindir: Path):
        self.bindir = bindir
        self.trace = bindir / "gh-trace.log"

    def respond(self, config: dict) -> None:
        (self.bindir / "gh-response.json").write_text(
            json.dumps(config), encoding="utf-8")

    def calls(self) -> list[list[str]]:
        if not self.trace.exists():
            return []
        return [json.loads(line)
                for line in self.trace.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture()
def gh(tmp_path, monkeypatch):
    bindir = tmp_path / "gh-bin"
    bindir.mkdir(mode=0o700)
    (bindir / "gh").write_text(GH_FAKE, encoding="utf-8")
    (bindir / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    return _FakeGh(bindir)


def _write_holder(hw, index: int, record: dict, kind: str = "tests") -> Path:
    hw.SLOT_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = hw.SLOT_DIR / f"{kind}-{index}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _ci_record(pid: int, repo="acme/storefront", run="10000000001", attempt="1",
               started=None) -> dict:
    return {
        "kind": "tests",
        "pid": pid,
        "cmd": ["pytest", "-q"],
        "cwd": "/tmp",
        "started": started or time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "repo": repo,
        "run": run,
        "attempt": attempt,
    }


def _iso_z(age_s: float) -> str:
    return datetime.fromtimestamp(time.time() - age_s, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _completed(conclusion: str = "failure", age_s: float = 600.0) -> dict:
    return {"status": "completed", "conclusion": conclusion, "updated_at": _iso_z(age_s)}


# --- Мismatch: попытка завершена, держатель жив --------------------------------


def test_mismatch_human_line(hw, gh, capsys):
    body = _completed("failure", age_s=600)
    gh.respond({"default": {"json": body}})
    _write_holder(hw, 0, _ci_record(os.getpid()))
    assert hw.main(["status", "--github-check"]) == 0
    out = capsys.readouterr().out
    assert ("ВНИМАНИЕ: GitHub: попытка 1 прогона 10000000001 завершена (failure) "
            f"в {body['updated_at']}") in out
    assert f"а держатель pid {os.getpid()} жив — место не освобождается само, проверь вручную" in out
    assert gh.calls() == [["api", "repos/acme/storefront/actions/runs/10000000001/attempts/1"]]


def test_mismatch_json_fields_and_summary(hw, gh, capsys):
    body = _completed("failure", age_s=600)
    gh.respond({"default": {"json": body}})
    _write_holder(hw, 0, _ci_record(os.getpid()))
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    github = report["kinds"]["tests"]["held"][0]["github"]
    assert github == {"state": "mismatch", "conclusion": "failure",
                      "completed_at": body["updated_at"], "attempt": "1",
                      "run": "10000000001", "repo": "acme/storefront"}
    assert report["github_check"] == {"mismatch": 1, "unknown": 0, "running": 0}


# --- Running: попытка ещё идёт, строки нет --------------------------------------


def test_running_json_state_without_human_line(hw, gh, capsys):
    gh.respond({"default": {"json": {"status": "in_progress", "conclusion": None}}})
    _write_holder(hw, 0, _ci_record(os.getpid()))
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kinds"]["tests"]["held"][0]["github"] == {"state": "running"}
    assert report["github_check"] == {"mismatch": 0, "unknown": 0, "running": 1}
    assert hw.main(["status", "--github-check"]) == 0
    out = capsys.readouterr().out
    assert "ВНИМАНИЕ" not in out
    assert "GitHub" not in out  # running — молчим
    assert len(gh.calls()) == 2  # по одной проверке на каждый из двух вызовов status


# --- Повтор прогона: сверка именно по попытке держателя --------------------------


def test_retry_checks_holder_attempt(hw, gh, capsys):
    gh.respond({
        "routes": {"attempts/1": {"json": _completed("failure", age_s=600)},
                   "attempts/2": {"json": {"status": "in_progress"}}},
        "default": {"json": {"status": "in_progress"}},
    })
    _write_holder(hw, 0, _ci_record(os.getpid(), attempt="1"))
    _write_holder(hw, 1, _ci_record(os.getpid(), attempt="2"))
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    held = report["kinds"]["tests"]["held"]
    assert held[0]["github"]["state"] == "mismatch"  # попытка 1 завершена
    assert held[1]["github"]["state"] == "running"  # попытка 2 идёт
    urls = [call[1] for call in gh.calls()]
    assert urls == ["repos/acme/storefront/actions/runs/10000000001/attempts/1",
                    "repos/acme/storefront/actions/runs/10000000001/attempts/2"]
    assert report["github_check"] == {"mismatch": 1, "unknown": 0, "running": 1}


def test_duplicate_triples_single_gh_call(hw, gh, capsys):
    gh.respond({"default": {"json": _completed("failure", age_s=600)}})
    _write_holder(hw, 0, _ci_record(os.getpid()))
    _write_holder(hw, 1, _ci_record(os.getpid()))
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["github_check"] == {"mismatch": 2, "unknown": 0, "running": 0}
    assert len(gh.calls()) == 1  # одна проверка на уникальную тройку


# --- gh недоступен: ненулевой код -----------------------------------------------


def test_gh_nonzero_exit_unknown(hw, gh, capsys):
    gh.respond({"default": {"exit": 1}})
    _write_holder(hw, 0, _ci_record(os.getpid()))
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kinds"]["tests"]["held"][0]["github"] == {
        "state": "unknown", "reason": "github_unavailable"}
    assert report["github_check"] == {"mismatch": 0, "unknown": 1, "running": 0}
    assert len(gh.calls()) == 1


def test_gh_non_json_output_unknown(hw, gh, capsys):
    gh.respond({"default": {"raw": "not json at all"}})
    _write_holder(hw, 0, _ci_record(os.getpid()))
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kinds"]["tests"]["held"][0]["github"] == {
        "state": "unknown", "reason": "github_unavailable"}


# --- Нет attempt / нет repo: не CI-задание или no_attempt ------------------------


def test_no_attempt_unknown_without_gh(hw, gh, capsys):
    record = _ci_record(os.getpid())
    del record["attempt"]
    _write_holder(hw, 0, record)
    assert hw.main(["status", "--github-check"]) == 0
    out = capsys.readouterr().out
    assert "GitHub: не проверено (no_attempt)" in out  # строка под слотом
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kinds"]["tests"]["held"][0]["github"] == {
        "state": "unknown", "reason": "no_attempt"}
    assert report["github_check"] == {"mismatch": 0, "unknown": 1, "running": 0}
    assert gh.calls() == []  # без attempt в сеть не ходим


def test_local_holder_no_github_field(hw, gh, capsys):
    record = _ci_record(os.getpid())
    for key in ("repo", "run", "attempt"):
        del record[key]
    _write_holder(hw, 0, record)
    assert hw.main(["status", "--github-check"]) == 0
    out = capsys.readouterr().out
    assert "GitHub" not in out  # локальная задача — поля github нет
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert "github" not in report["kinds"]["tests"]["held"][0]
    assert report["github_check"] == {"mismatch": 0, "unknown": 0, "running": 0}
    assert gh.calls() == []


# --- Мёртвый pid: сигнала нет ----------------------------------------------------


def test_dead_pid_record_dropped_no_signal(hw, gh, capsys):
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    gh.respond({"default": {"json": _completed("failure", age_s=600)}})
    _write_holder(hw, 0, _ci_record(proc.pid))
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    # мёртвая запись снята существующей логикой _read_holder — сигнала нет
    assert report["kinds"]["tests"]["held"][0] is None
    assert report["github_check"] == {"mismatch": 0, "unknown": 0, "running": 0}
    assert gh.calls() == []


def test_dead_pid_holder_dead_reason(hw, gh):
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    gh.respond({"default": {"json": _completed("failure", age_s=600)}})
    # напрямую функции сверки: запись с мёртвым pid, gh уже отвечал completed
    info = hw._github_check_holder(_ci_record(proc.pid), {})
    assert info == {"state": "unknown", "reason": "holder_dead"}
    assert len(gh.calls()) == 1


# --- Свежее завершение и переиспользованный pid ---------------------------------


def test_just_completed_unknown(hw, gh, capsys):
    gh.respond({"default": {"json": _completed("failure", age_s=1)}})
    _write_holder(hw, 0, _ci_record(os.getpid()))
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kinds"]["tests"]["held"][0]["github"] == {
        "state": "unknown", "reason": "just_completed"}


def test_pid_reused_identity_unknown(hw, gh, capsys):
    # started записи сильно раньше старта процесса: pid переиспользован
    long_ago = time.strftime("%Y-%m-%dT%H:%M:%S%z",
                             time.localtime(time.time() - 400 * 86400))
    gh.respond({"default": {"json": _completed("failure", age_s=600)}})
    _write_holder(hw, 0, _ci_record(os.getpid(), started=long_ago))
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kinds"]["tests"]["held"][0]["github"] == {
        "state": "unknown", "reason": "identity_unknown"}


# --- Без флага в сеть не ходим ---------------------------------------------------


def test_without_flag_no_gh_calls(hw, gh, capsys):
    gh.respond({"default": {"json": _completed("failure", age_s=600)}})
    _write_holder(hw, 0, _ci_record(os.getpid()))
    assert hw.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "ВНИМАНИЕ" not in out
    assert "GitHub" not in out
    assert gh.calls() == []  # фальшивый gh не оставил файла-следа
    assert hw.main(["status", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert "github_check" not in report
    assert "github" not in report["kinds"]["tests"]["held"][0]
    assert gh.calls() == []


# --- --github-check несовместим с --safe-json ------------------------------------


def test_github_check_rejects_safe_json(hw, gh, capsys):
    with pytest.raises(SystemExit) as exc:
        hw.main(["status", "--github-check", "--safe-json"])
    assert exc.value.code == 2  # argparse-ошибка
    assert "несовместим" in capsys.readouterr().err
    assert gh.calls() == []


# --- Запись attempt в _record ----------------------------------------------------


def test_record_writes_attempt(hw, monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/storefront")
    monkeypatch.setenv("GITHUB_RUN_ID", "10000000001")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    record = hw._record(kind="tests", cmd=["pytest"])
    assert record["attempt"] == "2"
    assert record["repo"] == "acme/storefront"
    assert record["run"] == "10000000001"


@pytest.mark.parametrize("bad", ["abc", "0", "", "1234567"])
def test_record_skips_bad_attempt(hw, monkeypatch, bad):
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/storefront")
    monkeypatch.setenv("GITHUB_RUN_ID", "10000000001")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", bad)
    record = hw._record(kind="tests", cmd=["pytest"])
    assert "attempt" not in record  # не целое 1–6 цифр и > 0 — поля нет


# --- Опасные значения repo: bad_fields, gh не зовётся ----------------------------


def test_bad_repo_bad_fields_no_gh(hw, gh, capsys):
    _write_holder(hw, 0, _ci_record(os.getpid(), repo='acme/"; rm -rf /'))
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kinds"]["tests"]["held"][0]["github"] == {
        "state": "unknown", "reason": "bad_fields"}
    assert gh.calls() == []  # сырые значения в команду не подставляются


# --- Круг 1 ревью: зомби, точная метка started, нулевая попытка, чужой статус ----


def _github_of(hw, capsys) -> dict:
    assert hw.main(["status", "--json", "--github-check"]) == 0
    return json.loads(capsys.readouterr().out)["kinds"]["tests"]["held"][0]["github"]


def test_zombie_holder_is_not_mismatch(hw, gh, capsys):
    gh.respond({"default": {"json": _completed("failure", age_s=600)}})
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:  # ждём, пока ребёнок станет зомби (без wait)
            stat = Path(f"/proc/{child.pid}/stat").read_text(encoding="utf-8")
            if stat.rsplit(")", 1)[1].split()[0] == "Z":
                break
            time.sleep(0.02)
        else:
            pytest.fail("ребёнок не стал зомби")
        _write_holder(hw, 0, _ci_record(child.pid, started=started))
        assert _github_of(hw, capsys) == {"state": "unknown", "reason": "holder_dead"}
    finally:
        child.wait()


def test_start_skew_uses_exact_started_stamp(hw, gh, capsys, monkeypatch):
    gh.respond({"default": {"json": _completed("failure", age_s=600)}})
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - 100))
    stamp = hw._started_stamp(started)
    _write_holder(hw, 0, _ci_record(os.getpid(), started=started))
    monkeypatch.setattr(hw, "_proc_state_and_start", lambda pid: ("S", stamp + 5.5))
    assert _github_of(hw, capsys) == {"state": "unknown", "reason": "identity_unknown"}
    monkeypatch.setattr(hw, "_proc_state_and_start", lambda pid: ("S", stamp + 4.5))
    assert _github_of(hw, capsys)["state"] == "mismatch"


@pytest.mark.parametrize("attempt,run", [("000", "10000000001"), ("1", "0")])
def test_zero_attempt_or_run_is_bad_fields_without_gh(hw, gh, capsys, attempt, run):
    _write_holder(hw, 0, _ci_record(os.getpid(), attempt=attempt, run=run))
    assert _github_of(hw, capsys) == {"state": "unknown", "reason": "bad_fields"}
    assert gh.calls() == []


@pytest.mark.parametrize("status", ["", "weird", "COMPLETED"])
def test_unfamiliar_status_is_unknown(hw, gh, capsys, status):
    gh.respond({"default": {"json": {"status": status, "conclusion": None}}})
    _write_holder(hw, 0, _ci_record(os.getpid()))
    assert _github_of(hw, capsys) == {"state": "unknown", "reason": "unknown_status"}


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting", "requested", "pending"])
def test_active_statuses_are_running(hw, gh, capsys, status):
    gh.respond({"default": {"json": {"status": status, "conclusion": None}}})
    _write_holder(hw, 0, _ci_record(os.getpid()))
    assert _github_of(hw, capsys) == {"state": "running"}


# --- Круг 2 ревью: сигнал только из текущей сверки, состояние и старт одним чтением ---


def test_forged_github_field_ignored_without_flag(hw, gh, capsys):
    record = _ci_record(os.getpid())
    record["github"] = {"state": "mismatch", "attempt": "1", "run": "1", "conclusion": "failure",
                        "completed_at": "2026-01-01T00:00:00Z"}
    _write_holder(hw, 0, record)
    assert hw.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "ВНИМАНИЕ" not in out and "GitHub" not in out
    assert hw.main(["status", "--json"]) == 0
    assert "github" not in json.loads(capsys.readouterr().out)["kinds"]["tests"]["held"][0]
    assert gh.calls() == []


def test_forged_github_field_dropped_for_local_holder_with_flag(hw, gh, capsys):
    record = _ci_record(os.getpid())
    del record["repo"], record["run"], record["attempt"]
    record["github"] = {"state": "mismatch"}
    _write_holder(hw, 0, record)
    assert hw.main(["status", "--json", "--github-check"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert "github" not in report["kinds"]["tests"]["held"][0]
    assert report["github_check"] == {"mismatch": 0, "unknown": 0, "running": 0}


def test_state_and_start_come_from_one_stat_read(hw, monkeypatch):
    reads = []
    real = hw._read_stat_fields

    def counting(pid):
        reads.append(pid)
        return real(pid)

    monkeypatch.setattr(hw, "_read_stat_fields", counting)
    state, start = hw._proc_state_and_start(os.getpid())
    assert state not in ("Z", "X") and start <= time.time()
    assert reads == [os.getpid()]


# --- Заметка ревью #835: urgent берётся из того же held, что и сверка -------------


def test_urgent_shares_held_record_github_field(hw, gh, capsys):
    record = _ci_record(os.getpid())
    record["urgent"] = True
    record["github"] = {"state": "mismatch"}  # подложное поле из файла записи
    _write_holder(hw, 0, record)
    assert hw.main(["status", "--json"]) == 0
    tests = json.loads(capsys.readouterr().out)["kinds"]["tests"]
    assert tests["urgent"] is not None and "github" not in tests["urgent"]
    gh.respond({"default": {"json": {"status": "in_progress"}}})
    assert hw.main(["status", "--json", "--github-check"]) == 0
    tests = json.loads(capsys.readouterr().out)["kinds"]["tests"]
    assert tests["urgent"]["github"] == {"state": "running"} == tests["held"][0]["github"]
