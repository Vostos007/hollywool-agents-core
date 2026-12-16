import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_ci


@pytest.mark.parametrize('operation', ['read', 'lock', 'write'])
def test_storage_failures_sleep(tmp_path, monkeypatch, capsys, operation):
    path = tmp_path / 'budget.json'
    path.write_text('{"schema":1,"window":277,"used":0}')
    times = []
    def stop(seconds):
        times.append(seconds)
        raise StopIteration
    budget = hw_ci.GhBudget(path, 10, lambda: 1000000, stop)
    if operation == 'read':
        monkeypatch.setattr(budget, '_read', lambda: (_ for _ in ()).throw(PermissionError()))
    elif operation == 'write':
        monkeypatch.setattr(budget, '_write', lambda state: (_ for _ in ()).throw(PermissionError()))
    else:
        monkeypatch.setattr(hw_ci.fcntl, 'flock', lambda *args: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(StopIteration):
        budget.take(1000)
    assert times == [800]
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_budget_crossing_hour_under_lock(tmp_path, monkeypatch):
    path = tmp_path / 'budget.json'
    clock = [3599]
    first = hw_ci.GhBudget(path, 1, lambda: clock[0], lambda _: None)
    second = hw_ci.GhBudget(path, 1, lambda: clock[0], lambda _: None)
    flock = hw_ci.fcntl.flock
    entered = [False]

    def interleave(fd, operation):
        if not entered[0]:
            entered[0] = True
            clock[0] = 3600
            assert second.take(None)
        return flock(fd, operation)

    monkeypatch.setattr(hw_ci.fcntl, 'flock', interleave)
    assert not first.take(None)
    assert not second.take(None)
    clock[0] = 3599
    assert not first.take(None)


def test_corrupt_budget_recovers_after_reset_even_if_share_changes(tmp_path):
    path = tmp_path / 'budget.json'
    path.write_text('bad')
    clock = [1000000]
    def sleep(seconds):
        clock[0] += seconds
    first = hw_ci.GhBudget(path, 2, lambda: clock[0], sleep)
    assert not first.take(100)
    second = hw_ci.GhBudget(path, 100, lambda: clock[0], sleep)
    assert second.take(1000)
    assert clock[0] == 1000800
