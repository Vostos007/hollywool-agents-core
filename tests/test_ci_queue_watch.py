"""Сторож очереди CI install/ci/queue_watch.py.

Решение владельца 24.11: облачный CI — крайняя мера, не основной канал.
Включить переменную CI_RUNNER=cloud сторож вправе только когда ВСЕ свои
раннеры заняты или офлайн И самая старая ожидающая работа стоит дольше
``STUCK_MIN`` минут — два замера подряд. Выключить — как только хотя бы
один свой раннер свободен и онлайн. Каждое решение — строка в журнале;
сбой gh/сети — ничего не менять; ``--dry-run`` ничего не пишет.

Сеть не используется: ``gh`` подменяется скриптом-заглушкой на PATH,
который логирует все свои вызовы и раздаёт JSON из переменных окружения.

Фикстуры — в точной форме ответов GitHub API (docs.github.com, REST API
Actions): раннеры — ``total_count`` + ``runners[]`` с полями id, name, os,
``status`` ("online"|"offline"), ``busy`` (bool), labels[]; очередь —
``total_count`` + ``workflow_runs[]`` с полями id, name, ``status`` и
``created_at``; переменные — ``total_count`` + ``variables[]`` (name, value).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "install" / "ci" / "queue_watch.py"


def _load_script():
    import importlib.util

    spec = importlib.util.spec_from_file_location("queue_watch", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

REPO = "Vostos007/hollywool-agents"

STUB_GH = """\
#!/usr/bin/env python3
import json, os, sys
calls = os.environ["QUEUE_CALLS_FILE"]
with open(calls, "a") as f:
    f.write("\\x00".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if os.environ.get("QUEUE_GH_FAIL") == "1" and args[0] == "api":
    print("api failure stub", file=sys.stderr)
    sys.exit(1)
if args[0] == "variable" and os.environ.get("QUEUE_GH_SET_FAIL") == "1":
    print("variable write failure stub", file=sys.stderr)
    sys.exit(1)
if args[0] == "api":
    url = args[1]
    if "/actions/runners" in url:
        print(os.environ["QUEUE_FIXTURE_RUNNERS"])
    elif "/actions/runs" in url:
        print(os.environ["QUEUE_FIXTURE_RUNS"])
    elif "/actions/variables" in url:
        print(os.environ["QUEUE_FIXTURE_VARS"])
    else:
        print("{}")
    sys.exit(0)
# variable set / variable delete — запись: успех
sys.exit(0)
"""


def _iso(minutes_ago: float) -> str:
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _runners(*states: str) -> str:
    """states: 'busy', 'free', 'offline' — по одному на каждого из двух своих раннеров.

    Точная форма ответа GET /repos/{owner}/{repo}/actions/runners: у раннера
    нет поля ``online`` — есть строка ``status`` и булев ``busy``.
    """
    table = {
        "busy": {"status": "online", "busy": True},
        "free": {"status": "online", "busy": False},
        "offline": {"status": "offline", "busy": False},
    }
    names = ("agents-linux-work-1", "agents-linux-work-2")
    runners = [
        {
            "id": 10 + i,
            "name": n,
            "os": "Linux",
            "status": table[s]["status"],
            "busy": table[s]["busy"],
            "labels": [
                {"id": 1, "name": "self-hosted", "type": "read-only"},
                {"id": 2, "name": "linux", "type": "read-only"},
            ],
        }
        for i, (n, s) in enumerate(zip(names, states))
    ]
    return json.dumps({"total_count": len(runners), "runners": runners})


def _runs(*minutes_ago: float) -> str:
    """Точная форма ответа GET /repos/{owner}/{repo}/actions/runs?status=queued."""
    runs = [
        {"id": 1000 + i, "name": "ci", "status": "queued", "created_at": _iso(m)}
        for i, m in enumerate(minutes_ago)
    ]
    return json.dumps({"total_count": len(runs), "workflow_runs": runs})


def _vars(value: str | None) -> str:
    items = [] if value is None else [{"name": "CI_RUNNER", "value": value}]
    return json.dumps({"variables": items})


class World:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.state_dir = tmp_path / "state"
        self.calls = tmp_path / "gh_calls.log"
        self.calls.write_text("")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        self.gh_stub = bin_dir / "gh"
        self.gh_stub.write_text(STUB_GH)
        self.gh_stub.chmod(self.gh_stub.stat().st_mode | stat.S_IEXEC)
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HW_CI_STATE_DIR": str(self.state_dir),
            "QUEUE_CALLS_FILE": str(self.calls),
            "QUEUE_FIXTURE_RUNNERS": _runners("busy", "busy"),
            "QUEUE_FIXTURE_RUNS": _runs(),
            "QUEUE_FIXTURE_VARS": _vars(None),
            "GITHUB_REPOSITORY": REPO,
        }

    def set_fixtures(self, runners: str, runs: str, vars_: str) -> None:
        self.env.update(
            QUEUE_FIXTURE_RUNNERS=runners,
            QUEUE_FIXTURE_RUNS=runs,
            QUEUE_FIXTURE_VARS=vars_,
        )

    def run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True, text=True, env=dict(self.env), timeout=60,
        )

    def calls_since(self, marker: int) -> list[str]:
        lines = self.calls.read_text().splitlines()
        return [l.replace("\x00", " ") for l in lines[marker:]]

    def marker(self) -> int:
        return len(self.calls.read_text().splitlines())

    @property
    def log(self) -> str:
        f = self.state_dir / "queue_watch.log"
        return f.read_text(encoding="utf-8") if f.exists() else ""


def write_calls(world: World, verb: str) -> bool:
    return any(c.startswith(verb) for c in world.calls_since(0))


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


# --- (а) все заняты + очередь 31 мин: включение облака на ВТОРОМ замере ----------


def test_all_busy_and_queue_stuck_31min_enables_cloud_on_second_measurement(world):
    world.set_fixtures(_runners("busy", "busy"), _runs(31), _vars(None))
    first = world.run()
    assert first.returncode == 0, first.stderr
    assert not any("variable set" in c for c in world.calls_since(0)), (
        "один замер облако не включает"
    )
    second = world.run()
    assert second.returncode == 0, second.stderr
    sets = [c for c in world.calls_since(world.marker() - 1) if "variable set" in c]
    assert sets, "второй замер обязан включить облако"
    assert "CI_RUNNER" in sets[-1] and "cloud" in sets[-1]
    assert "decision=enable" in world.log
    assert "outcome=applied" in world.log, "журнал пишет исход после применения"


def test_stuck_31min_one_measurement_does_not_enable(world):
    world.set_fixtures(_runners("busy", "busy"), _runs(31), _vars(None))
    proc = world.run()
    assert proc.returncode == 0, proc.stderr
    assert not any("variable set" in c or "variable delete" in c
                   for c in world.calls_since(0))


# --- (в) очередь 10 мин — облако не включается ----------------------------------


def test_queue_only_10min_keeps_cloud_off(world):
    world.set_fixtures(_runners("busy", "busy"), _runs(10), _vars(None))
    for _ in range(2):
        proc = world.run()
        assert proc.returncode == 0, proc.stderr
    assert not any("variable set" in c for c in world.calls_since(0))


def test_queue_exactly_stuck_min_is_not_stuck():
    """«Дольше STUCK_MIN» — строго: ровно 30 минут ещё не крайняя мера.
    Чистая функция is_stuck: у границы сравнение строгое; без своих раннеров
    или без очереди — не застрявший случай."""
    mod = _load_script()
    assert mod.is_stuck(own_total=2, free=0, age_min=30.0, stuck_min=30) is False
    assert mod.is_stuck(own_total=2, free=0, age_min=30.001, stuck_min=30) is True
    assert mod.is_stuck(own_total=0, free=0, age_min=90.0, stuck_min=30) is False
    assert mod.is_stuck(own_total=2, free=0, age_min=None, stuck_min=30) is False


# --- (г) свободный раннер — выключить облако ------------------------------------


def test_free_runner_deletes_cloud_variable(world):
    world.set_fixtures(_runners("free", "busy"), _runs(45), _vars("cloud"))
    proc = world.run()
    assert proc.returncode == 0, proc.stderr
    deletes = [c for c in world.calls_since(0) if "variable delete" in c]
    assert deletes and "CI_RUNNER" in deletes[-1]
    assert "decision=disable" in world.log
    assert "outcome=applied" in world.log, "журнал пишет исход после применения"


def test_owner_set_self_variable_is_never_deleted(world):
    """CI_RUNNER=self — явный выбор владельца: сторож его не трогает."""
    world.set_fixtures(_runners("free", "busy"), _runs(45), _vars("self"))
    proc = world.run()
    assert proc.returncode == 0, proc.stderr
    assert not any("variable delete" in c for c in world.calls_since(0))


def test_already_cloud_and_all_busy_is_idempotent(world):
    world.set_fixtures(_runners("busy", "busy"), _runs(31), _vars("cloud"))
    proc = world.run()
    assert proc.returncode == 0, proc.stderr
    assert not any("variable set" in c or "variable delete" in c
                   for c in world.calls_since(0))


# --- (д) сбой gh — ничего не менять --------------------------------------------


def test_gh_failure_changes_nothing_and_is_logged(world):
    world.set_fixtures(_runners("busy", "busy"), _runs(31), _vars(None))
    world.env["QUEUE_GH_FAIL"] = "1"
    first = world.run()
    assert first.returncode == 0, "штатно обработанный сбой не краснит сторож"
    world.env["QUEUE_GH_FAIL"] = "0"
    second = world.run()
    assert second.returncode == 0, second.stderr
    assert not any("variable set" in c for c in world.calls_since(0)), (
        "сбой сбросил счётчик двух замеров: облако не включается"
    )
    assert "decision=fail" in world.log


# --- (е) --dry-run не пишет ничего ----------------------------------------------


def test_dry_run_performs_no_writes(world):
    world.set_fixtures(_runners("busy", "busy"), _runs(31), _vars(None))
    first = world.run()  # первый замер: счётчик в состоянии, облако ещё выключено
    assert first.returncode == 0
    marker = world.marker()
    log_before = world.log
    state_before = (
        (world.state_dir / "queue_watch_state.json").read_text()
        if (world.state_dir / "queue_watch_state.json").exists() else ""
    )
    world.set_fixtures(_runners("busy", "busy"), _runs(31), _vars(None))
    proc = world.run("--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "cloud" in proc.stdout, "dry-run печатает решение"
    new_calls = world.calls_since(marker)
    assert not any("variable set" in c or "variable delete" in c for c in new_calls), (
        "dry-run не вызывает запись в gh"
    )
    assert world.log == log_before, "dry-run не пишет журнал"
    state_after = (
        (world.state_dir / "queue_watch_state.json").read_text()
        if (world.state_dir / "queue_watch_state.json").exists() else ""
    )
    assert state_after == state_before, "dry-run не пишет состояние"


# --- раннер online (status="online", busy=false) при CI_RUNNER=cloud — выключить -


def test_one_online_free_runner_with_cloud_disables(world):
    """Один свой раннер online и свободен при включённом облаке → disable.
    API отдаёт ``status``-строку, а не поле ``online`` — раньше сторож читал
    несуществующее поле и считал свободные свои раннеры офлайн (деньги)."""
    world.set_fixtures(_runners("free", "offline"), _runs(45), _vars("cloud"))
    proc = world.run()
    assert proc.returncode == 0, proc.stderr
    deletes = [c for c in world.calls_since(0) if "variable delete" in c]
    assert deletes and "CI_RUNNER" in deletes[-1]
    assert "decision=disable" in world.log
    assert "outcome=applied" in world.log, "журнал пишет исход после применения"


# --- сбой применения gh: журнал пишет исход ПОСЛЕ apply, rc ≠ 0 ------------------


def test_enable_apply_failure_logs_apply_failed_and_nonzero(world):
    world.set_fixtures(_runners("busy", "busy"), _runs(31), _vars(None))
    assert world.run().returncode == 0  # первый замер: счётчик, записи нет
    world.env["QUEUE_GH_SET_FAIL"] = "1"
    proc = world.run()
    assert proc.returncode != 0, "сбой применения — ненулевой код выхода"
    out = proc.stdout + world.log
    assert "decision=enable" in out
    assert "apply_failed" in out, "журнал фиксирует apply_failed с причиной"
    assert "outcome=applied" not in out, "журнал не пишет applied до/вместо сбоя"
    assert "Traceback" not in proc.stderr
    # Сброс счётчика после сбоя: облако включается только на втором замере подряд.
    world.env["QUEUE_GH_SET_FAIL"] = "0"
    marker = world.marker()
    assert world.run().returncode == 0
    assert not any("variable set" in c for c in world.calls_since(marker)), (
        "после apply_failed счётчик сброшен: включение только со второго замера"
    )
    assert world.run().returncode == 0
    sets = [c for c in world.calls_since(marker) if "variable set" in c]
    assert sets and "CI_RUNNER" in sets[-1]
    assert "outcome=applied" in world.log


def test_disable_apply_failure_logs_apply_failed_and_nonzero(world):
    world.set_fixtures(_runners("free", "busy"), _runs(45), _vars("cloud"))
    world.env["QUEUE_GH_SET_FAIL"] = "1"
    proc = world.run()
    assert proc.returncode != 0, "сбой применения — ненулевой код выхода"
    out = proc.stdout + world.log
    assert "decision=disable" in out and "apply_failed" in out
    assert "outcome=applied" not in out, "журнал не пишет applied при сбое"
    assert "Traceback" not in proc.stderr
    # Повтор без сбоя выключает облако и пишет исход.
    world.env["QUEUE_GH_SET_FAIL"] = "0"
    marker = world.marker()
    proc2 = world.run()
    assert proc2.returncode == 0, proc2.stderr
    assert any("variable delete" in c for c in world.calls_since(marker))
    assert "decision=disable" in world.log and "outcome=applied" in world.log


# --- неожиданная форма ответа API → decision=fail, ничего не менять, rc ≠ 0 ------

BAD_RUNNERS = {
    "не dict": "[]",
    "нет ключа": "{}",
    "не список": '{"runners": {}}',
    "неверный тип": '{"runners": [{"name": "agents-linux-work-1", "status": true, "busy": false}]}',
    "элемент не объект": '{"runners": [1]}',
}

BAD_RUNS = {
    "не dict": "[]",
    "нет ключа": '{"total_count": 0}',
    "не список": '{"workflow_runs": {}}',
    "неверный тип": '{"workflow_runs": [{"id": 1, "status": "queued", "created_at": 123}]}',
}

BAD_VARS = {
    "не dict": "[]",
    "нет ключа": '{"total_count": 0}',
    "не список": '{"variables": {}}',
    "неверный тип": '{"variables": [{"name": "CI_RUNNER", "value": null}]}',
}


def _assert_bad_response(world, payload_runners, payload_runs, payload_vars, label):
    world.set_fixtures(payload_runners, payload_runs, payload_vars)
    proc = world.run()
    assert proc.returncode != 0, f"{label}: неожиданный ответ API — rc ≠ 0"
    assert "decision=fail" in proc.stdout, f"{label}: decision=fail в выводе"
    assert "decision=fail" in world.log, f"{label}: decision=fail в журнале"
    assert "Traceback" not in proc.stderr, f"{label}: без трассировки"
    assert not any(
        "variable set" in c or "variable delete" in c for c in world.calls_since(0)
    ), f"{label}: ничего не менять"


@pytest.mark.parametrize("case", sorted(BAD_RUNNERS))
def test_bad_runners_response_fails_clean(world, case):
    _assert_bad_response(world, BAD_RUNNERS[case], _runs(31), _vars(None), f"runners/{case}")


@pytest.mark.parametrize("case", sorted(BAD_RUNS))
def test_bad_runs_response_fails_clean(world, case):
    _assert_bad_response(world, _runners("busy", "busy"), BAD_RUNS[case], _vars(None), f"runs/{case}")


@pytest.mark.parametrize("case", sorted(BAD_VARS))
def test_bad_vars_response_fails_clean(world, case):
    _assert_bad_response(world, _runners("busy", "busy"), _runs(31), BAD_VARS[case], f"vars/{case}")


# --- прочие правила --------------------------------------------------------------


def test_no_own_runners_seen_is_fail_safe_to_off(world):
    """Своих раннеров в API нет — включать облако нельзя: вечный облако опасен."""
    world.set_fixtures(_runners(), _runs(90), _vars(None))
    for _ in range(2):
        proc = world.run()
        assert proc.returncode == 0, proc.stderr
    assert not any("variable set" in c for c in world.calls_since(0))


def test_every_decision_is_logged(world):
    world.set_fixtures(_runners("busy", "busy"), _runs(31), _vars(None))
    world.run()
    world.run()
    lines = [l for l in world.log.splitlines() if l.strip()]
    assert len(lines) >= 2, "каждый замер — строка в журнале"
    for line in lines:
        assert "decision=" in line
