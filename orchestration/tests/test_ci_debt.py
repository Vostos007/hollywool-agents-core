"""Список долга: запись точным SHA, снятие только зелёным полным набором на том же SHA."""
import copy
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import ci_debt  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40


# Запись: точный SHA при выкате после лёгкой проверки.


def test_record_writes_exact_sha():
    out = ci_debt.record([], "demo-shop", SHA_A)
    assert out == [{"repo": "demo-shop", "sha": SHA_A}]


def test_record_is_idempotent():
    once = ci_debt.record([], "demo-shop", SHA_A)
    twice = ci_debt.record(once, "demo-shop", SHA_A)
    assert twice == once


def test_record_keeps_old_unverified_sha():
    out = ci_debt.record(ci_debt.record([], "demo-shop", SHA_A), "demo-shop", SHA_B)
    assert out == [
        {"repo": "demo-shop", "sha": SHA_A},
        {"repo": "demo-shop", "sha": SHA_B},
    ]


def test_record_rejects_short_sha():
    with pytest.raises(ValueError):
        ci_debt.record([], "demo-shop", "abc1234")


def test_record_rejects_bad_repo():
    with pytest.raises(ValueError):
        ci_debt.record([], "", SHA_A)
    with pytest.raises(ValueError):
        ci_debt.record([], "repo/с路径", SHA_A)
    with pytest.raises(ValueError):
        ci_debt.record([], None, SHA_A)


def test_record_rejects_bad_entries():
    with pytest.raises(ValueError):
        ci_debt.record([{"repo": "demo-shop"}], "demo-shop", SHA_A)


# Снятие: только зелёный полный набор на том же SHA.


def test_settle_removes_on_green_full_same_sha():
    entries = ci_debt.record([], "demo-shop", SHA_A)
    assert ci_debt.settle(entries, "demo-shop", SHA_A, "full", True) == []


def test_settle_keeps_entry_on_green_full_other_sha():
    entries = ci_debt.record([], "demo-shop", SHA_A)
    snapshot = copy.deepcopy(entries)
    assert ci_debt.settle(entries, "demo-shop", SHA_B, "full", True) == snapshot
    assert entries == snapshot and snapshot


def test_settle_keeps_entry_on_green_full_other_repo():
    entries = ci_debt.record([], "demo-shop", SHA_A)
    snapshot = copy.deepcopy(entries)
    assert ci_debt.settle(entries, "demo-api", SHA_A, "full", True) == snapshot
    assert entries == snapshot and snapshot


def test_settle_keeps_entry_on_red_full_same_sha():
    entries = ci_debt.record([], "demo-shop", SHA_A)
    snapshot = copy.deepcopy(entries)
    assert ci_debt.settle(entries, "demo-shop", SHA_A, "full", False) == snapshot
    assert entries == snapshot and snapshot


def test_settle_keeps_entry_on_green_light_same_sha():
    entries = ci_debt.record([], "demo-shop", SHA_A)
    snapshot = copy.deepcopy(entries)
    assert ci_debt.settle(entries, "demo-shop", SHA_A, "light", True) == snapshot
    assert entries == snapshot and snapshot


def test_settle_removes_only_the_matching_entry():
    entries = ci_debt.record(ci_debt.record([], "demo-shop", SHA_A), "demo-api", SHA_B)
    out = ci_debt.settle(entries, "demo-shop", SHA_A, "full", True)
    assert out == [{"repo": "demo-api", "sha": SHA_B}]


def test_settle_rejects_non_bool_green():
    entries = ci_debt.record([], "demo-shop", SHA_A)
    with pytest.raises(ValueError):
        ci_debt.settle(entries, "demo-shop", SHA_A, "full", "да")


# Куда идёт долг: облако днём при бюджете, ночь на своём сервере.


def test_plan_day_within_budget_goes_to_cloud():
    out = ci_debt.plan(12, 14.99)
    assert (out["action"], out["place"]) == ("run", "cloud")


def test_plan_day_budget_spent_waits_for_night():
    out = ci_debt.plan(12, 15.0)
    assert out["action"] == "wait_night"
    assert out["place"] != "cloud"
    assert "ждёт ночи" in out["reason"]


def test_plan_night_runs_on_own_even_without_budget():
    for hour in (22, 0, 6):
        out = ci_debt.plan(hour, 15.0)
        assert (out["action"], out["place"]) == ("run", "own"), hour


def test_plan_day_boundaries():
    for hour in (7, 21):
        assert ci_debt.plan(hour, 0.0)["place"] == "cloud", hour


def test_plan_reason_is_one_line():
    for out in (ci_debt.plan(12, 14.99), ci_debt.plan(12, 15.0), ci_debt.plan(22, 15.0)):
        assert out["reason"] and "\n" not in out["reason"]


def test_plan_rejects_bad_input():
    with pytest.raises(ValueError):
        ci_debt.plan(24, 0.0)
    with pytest.raises(ValueError):
        ci_debt.plan(12, -0.01)
    with pytest.raises(ValueError):
        ci_debt.plan(12, True)
