"""Ночное окно 22:00-07:00 Paris: границы, таймзоны, потребители окна."""
import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import ci_debt  # noqa: E402
from night_window import NIGHT_END, NIGHT_START, TZ, hook_now, is_night, is_night_hour  # noqa: E402

MODULE = Path(__file__).resolve().parent.parent / "ci_decision.py"
UTC = ZoneInfo("UTC")


def _load_ci_decision():
    spec = importlib.util.spec_from_file_location("ci_decision_night_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cd = _load_ci_decision()


def test_window_is_22_to_7():
    assert (NIGHT_START, NIGHT_END) == (22, 7)
    assert (cd.NIGHT_START, cd.NIGHT_END) == (22, 7)  # реэкспорт из night_window


def test_naive_boundaries_paris():
    assert is_night(datetime(2026, 11, 23, 21, 59)) is False
    assert is_night(datetime(2026, 11, 23, 22, 0)) is True
    assert is_night(datetime(2026, 11, 23, 6, 59)) is True
    assert is_night(datetime(2026, 11, 20, 7, 0)) is False


def test_is_night_hour():
    assert is_night_hour(21) is False
    assert is_night_hour(22) is True
    assert is_night_hour(23) is True
    assert is_night_hour(0) is True
    assert is_night_hour(6) is True
    assert is_night_hour(7) is False


def test_aware_utc_converted_to_paris():
    # Зима (UTC+1): 20:59Z = 21:59 в Париже — день; 21:00Z = 22:00 — ночь.
    assert is_night(datetime(2026, 11, 23, 20, 59, tzinfo=UTC)) is False
    assert is_night(datetime(2026, 11, 23, 21, 0, tzinfo=UTC)) is True
    # Лето (UTC+2): 19:59Z = 21:59 CEST — день; 20:00Z = 22:00 CEST — ночь.
    assert is_night(datetime(2026, 7, 10, 19, 59, tzinfo=UTC)) is False
    assert is_night(datetime(2026, 7, 10, 20, 0, tzinfo=UTC)) is True


def test_aware_paris_unchanged():
    assert is_night(datetime(2026, 11, 23, 23, 0, tzinfo=TZ)) is True
    assert is_night(datetime(2026, 11, 23, 12, 0, tzinfo=TZ)) is False


def test_hook_now_ignores_hw_now_without_hw_hook_test(monkeypatch):
    # возврат 1 Codex: HW_NOW действует только при HW_HOOK_TEST=1, иначе настоящие часы
    monkeypatch.setenv("HW_NOW", "2020-01-01T00:00:00")
    monkeypatch.delenv("HW_HOOK_TEST", raising=False)
    got = hook_now()
    assert abs((got - datetime.now(TZ)).total_seconds()) < 60
    monkeypatch.setenv("HW_HOOK_TEST", "1")
    assert hook_now() == datetime.fromisoformat("2020-01-01T00:00:00")


def test_hook_now_broken_value_ignored(monkeypatch):
    monkeypatch.setenv("HW_HOOK_TEST", "1")
    monkeypatch.setenv("HW_NOW", "не время")
    assert abs((hook_now() - datetime.now(TZ)).total_seconds()) < 60


def _decide(hour):
    classes = {"ordinary": ["docs/"], "risky": []}
    return cd.decide(["docs/a.md"], classes, hour, 0, 0.0, "push", True)


def test_ci_decision_uses_shared_window():
    assert _decide(22)["suite"] == "full"  # 22:00 уже ночь: полный набор
    assert _decide(21)["suite"] == "light"  # 21:00 ещё день
    assert _decide(6)["suite"] == "full" and _decide(7)["suite"] == "light"


def test_ci_debt_uses_shared_window():
    assert ci_debt.plan(22, 0.0)["place"] == "own"  # ночь: свой сервер
    assert ci_debt.plan(21, 0.0)["place"] == "cloud"  # день: облако при бюджете
