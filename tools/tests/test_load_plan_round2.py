import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_ci


def test_corrupt_budget_sleeps_without_request(tmp_path, capsys):
    path = tmp_path / 'budget.json'
    path.write_text('{broken')
    sleeps = []
    def stop(seconds):
        sleeps.append(seconds)
        raise StopIteration
    budget = hw_ci.GhBudget(path, 5, lambda: 1000000, stop)
    with pytest.raises(StopIteration):
        budget.take(1000)
    assert sleeps == [800]
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_missing_budget_allows_request(tmp_path):
    budget = hw_ci.GhBudget(tmp_path / 'budget.json', 5, lambda: 1000000, lambda s: None)
    assert budget.take(800)
    assert json.loads((tmp_path / 'budget.json').read_text())['used'] == 1


def test_unwritable_state_sleeps_without_request(tmp_path, capsys):
    parent = tmp_path / 'not-directory'
    parent.write_text('x')
    sleeps = []
    def stop(seconds):
        sleeps.append(seconds)
        raise StopIteration
    budget = hw_ci.GhBudget(parent / 'budget.json', 5, lambda: 1000000, stop)
    with pytest.raises(StopIteration):
        budget.take(1000)
    assert sleeps == [800]
    assert len(capsys.readouterr().err.splitlines()) == 1
