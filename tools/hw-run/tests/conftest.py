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
    # Общий почасовой бюджет запросов GitHub лежит в доме учётной записи (tools/hw_ci.py),
    # не в XDG_STATE_HOME: свёртка вердиктов (score --reconcile) берёт из него единицы за
    # вызовы gh — тесты не должны тратить живой счётчик хоста.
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
def permissive_registry(monkeypatch):
    """For tests of argv, levels and proofs that patch the roster with synthetic models: the
    registry gate itself is not under test there (test_hw_run_registry.py covers it)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "orchestration"))
    import model_registry

    monkeypatch.setattr(model_registry, "check", lambda *args, **kwargs: None)
