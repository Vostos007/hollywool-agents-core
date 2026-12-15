"""Shared fixtures for the hw-run tests."""
import sys
from pathlib import Path

import pytest


def pytest_configure(config):
    """SPD-03: `real` is a selectable marker, not only a skipif; `-m real` picks the
    tests that start the actual pasta+bwrap sandbox."""
    config.addinivalue_line(
        "markers", "real: starts the real pasta+bwrap sandbox (skipped without pasta/bwrap)")


@pytest.fixture(autouse=True)
def _private_state(tmp_path, monkeypatch, request):
    """Хранилище оценок hw_scores живёт в XDG_STATE_HOME; каждый тест получает свой
    временный, чтобы прогон тестов не писал в настоящее состояние (~/.local/state)."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    # Isolate all API usage accounting.
    monkeypatch.setenv("HW_GH_BUDGET_STATE", str(tmp_path / "gh-budget.json"))
    # Старые тесты проверяют форму разового запуска pi (--mode json, stdin закрыт, промпт
    # последним аргументом): они закреплены за выключателем. Режим rpc покрывает test_hw_switch.py.
    if request.module.__name__ == "test_hw_switch":
        monkeypatch.delenv("HW_RUN_PI_ONESHOT", raising=False)
    else:
        monkeypatch.setenv("HW_RUN_PI_ONESHOT", "1")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import limits
    monkeypatch.setattr(limits, "_read_orca", lambda: {"ok": False})


@pytest.fixture
def permissive_registry():
    pytest.fail("Private registry is unavailable offline")
