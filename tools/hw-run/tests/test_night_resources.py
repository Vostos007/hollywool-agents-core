"""No actual jobs or slots in daytime tests."""

import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_night as night
import hw_night_tests as runner


@pytest.mark.parametrize("hour", [6, 12, 22])
def test_no_daytime_cycle(hour, monkeypatch):
    monkeypatch.setattr(night, "_now", lambda: datetime(2026, 12, 12, hour, tzinfo=night.PARIS).timestamp())
    with pytest.raises(night.NightConfigError, match="Paris"):
        night.cmd_night(None)


def test_admission(monkeypatch):
    seen = []

    def run(kind, argv, **kwargs):
        seen.append((kind, argv, kwargs))
        cache_free.append(permit.NIGHT_CACHE_FREE)
        return 124, True

    cache_free = []
    permit = SimpleNamespace(NIGHT_CACHE_FREE=False, plan_add=lambda *a, **k: {"id": "p"}, run_result=run)
    assert runner.execute(permit, 1800, ["-q"], datetime(2026, 12, 12, 12, tzinfo=night.PARIS)) == 124
    assert not seen and permit.NIGHT_CACHE_FREE is False  # днём расчёт памяти прежний
    assert runner.execute(permit, 1800, ["-q"], datetime(2026, 12, 12, 2, tzinfo=night.PARIS)) == runner.CAPACITY_RC
    assert cache_free == [True]  # к запросу слота ночной расчёт уже включён
    kind, argv, kwargs = seen.pop()
    assert kind == "tests" and argv[1:3] == ["-m", "pytest"]
    assert kwargs["plan_token"] == "p"
    assert 600 < kwargs["max_runtime_s"] < 1800 - kwargs["timeout_s"]


def test_wrapper_uses_installed_runner(monkeypatch, tmp_path):
    calls = []

    def spawn(argv, **kwargs):
        assert kwargs["env"]["GITHUB_REPOSITORY"] == "Vostos007/hollywool-agents"
        assert not kwargs["env"].get("GITHUB_ACTIONS")
        calls.append(argv)
        return SimpleNamespace(returncode=124, stdout="", stderr="")

    monkeypatch.setattr(night.subprocess, "run", spawn)
    assert night._run([sys.executable, "-m", "pytest", "-q"], cwd=tmp_path, timeout=600)[0] == 124
    assert calls[0][1:] == ["-I", str(Path(runner.__file__).resolve()), "600", "-q"]

def test_test_step_preserves_shutdown_time(monkeypatch):
    monkeypatch.setattr(night, "_now", lambda: 10)
    assert night._test_timeout(1210) == 900
    assert night._test_timeout(610) is None


def test_daytime_admission_smoke_has_fixed_workload_and_timeout():
    calls = []

    def plan(kind, owner, **kwargs):
        calls.append((kind, owner, kwargs))
        return {"id": "p"}

    def admit(kind, command, **kwargs):
        calls.append((kind, command, kwargs))
        return 0, False

    permit = SimpleNamespace(plan_add=plan, run_result=admit, SLOTS={"tests": 1},
                             _read_record=lambda *_: None)
    assert runner.main(permit, ["--admission-smoke", "arbitrary.py"]) == 2
    assert not calls
    assert runner.main(permit, ["--admission-smoke"]) == 0
    assert calls[0] == ("tests", "night:hw-run", {"repo": "hollywool-agents", "estimate_s": 30})
    kind, command, options = calls[1]
    assert kind == "tests" and command[1:] == ["-I", str(Path(runner.__file__).resolve()),
                                                "--admission-child", str(runner.os.getpid())]
    assert options == {"plan_token": "p", "timeout_s": 300, "max_runtime_s": 30}


def test_smoke_requires_owned_slot_and_verifies_release(monkeypatch, capsys):
    monkeypatch.setattr(runner.os, "getpid", lambda: 21)
    permit = SimpleNamespace(
        SLOTS={"tests": 1}, _ancestor_pids=lambda _: {20}, _slot_lock_held=lambda *_: True,
        _read_record=lambda *_: {"pid": 20}, plan_add=lambda *_, **kw: {"id": "p"},
        run_result=lambda *_, **kw: (0, False),
    )
    assert runner.admission_child(permit, 19) == 1
    assert runner.admission_child(permit, 20) == 0
    assert "granted" in capsys.readouterr().out
    permit._read_record = lambda *_: {"pid": 21}
    assert runner.admission_smoke(permit) == 1
    assert "remains held" in capsys.readouterr().err


@pytest.mark.parametrize("budget, wait, runtime", [(600, 150, 390), (1800, 300, 1440), (2400, 600, 1740), (5400, 3600, 1740)])
def test_queue_wait_is_separate_from_test_runtime(budget, wait, runtime):
    seen = []
    permit = SimpleNamespace(plan_add=lambda *a, **k: {"id": "p"},
                             run_result=lambda *a, **k: seen.append(k) or (0, False))
    assert runner.execute(permit, budget, [], datetime(2026, 12, 12, 0, tzinfo=night.PARIS)) == 0
    assert (seen[0]["timeout_s"], seen[0]["max_runtime_s"]) == (wait, runtime)


@pytest.mark.parametrize("result, rc", [((124, True), runner.CAPACITY_RC), ((124, False), 124), ((1, False), 1)])
def test_full_queue_is_not_a_slow_test_run(result, rc):
    permit = SimpleNamespace(plan_add=lambda *a, **k: {"id": "p"}, run_result=lambda *a, **k: result)
    assert runner.execute(permit, 5400, [], datetime(2026, 12, 12, 0, tzinfo=night.PARIS)) == rc


def test_full_night_leaves_an_hour_for_the_queue(monkeypatch):
    monkeypatch.setattr(night, "_now", lambda: 0)
    assert night._test_timeout(6 * 3600) == runner.RUN_MAX_S + runner.WAIT_MAX_S
