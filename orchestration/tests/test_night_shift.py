"""Ночная смена: копия, полный набор, починка или откат, запись в бэклог."""
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import night_shift  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40


def _executor(step, sha, result=True, error=None, repo="storefront"):
    """Подставной исполнитель: помнит вызовы, даёт квитанцию или бросает."""
    calls = []

    def run(*args):
        calls.append(args)
        if error is not None:
            raise error
        if result is None:
            return None
        return {"step": step, "repo": repo, "sha": sha, "result": result}

    run.calls = calls
    return run


def _shift(risky=False, observe=False, debt=(), backup=None, full=None,
           repair=None, rollback=None, record=None, repo="storefront", sha=SHA_A):
    """Смена из подставных исполнителей; по умолчанию копия и набор зелёные."""
    return night_shift.run_shift(
        repo, sha, risky,
        backup=backup or _executor("backup", sha, repo=repo),
        run_full=full or _executor("full", sha, repo=repo),
        repair=repair or _executor("repair", sha, repo=repo),
        rollback=rollback or _executor("rollback", sha, repo=repo),
        record=record or _executor("record", sha, repo=repo),
        debt_entries=list(debt), observe=observe)


# Четыре случая спецификации: нет копии, неудачная починка, рискованный
# класс, долг снимается только зелёным полным набором на том же SHA.


def test_no_copy_receipt_means_no_repair_and_no_rollback():
    repair = _executor("repair", SHA_A)
    rollback = _executor("rollback", SHA_A)
    full = _executor("full", SHA_A, result=False)
    out = _shift(backup=_executor("backup", SHA_A, result=None), full=full,
                 repair=repair, rollback=rollback)
    assert repair.calls == []
    assert rollback.calls == []
    assert len(full.calls) == 1  # набор всё равно гоняется, запрет только на боевые шаги
    assert any("копии" in t for t in out["backlog"])


def test_failed_repair_ends_in_rollback():
    repair = _executor("repair", SHA_A, result=False)
    rollback = _executor("rollback", SHA_A)
    out = _shift(full=_executor("full", SHA_A, result=False), repair=repair,
                 rollback=rollback)
    assert len(repair.calls) == 1
    assert len(rollback.calls) == 1
    assert [r["step"] for r in out["steps"]] == [
        "backup", "full", "repair", "rollback", "record"]
    assert any("откат" in t for t in out["backlog"])


def test_risky_change_means_rollback_without_repair():
    repair = _executor("repair", SHA_A)
    rollback = _executor("rollback", SHA_A)
    out = _shift(risky=True, full=_executor("full", SHA_A, result=False),
                 repair=repair, rollback=rollback)
    assert repair.calls == []
    assert len(rollback.calls) == 1
    assert [r["step"] for r in out["steps"]] == ["backup", "full", "rollback", "record"]
    assert any("рискован" in t for t in out["backlog"])


def test_green_full_settles_debt_on_same_sha():
    debt = [{"repo": "storefront", "sha": SHA_A}]
    out = _shift(debt=debt)
    assert out["debt"] == []
    assert [r["step"] for r in out["steps"]] == ["backup", "full", "record"]


def test_green_receipt_for_other_sha_is_not_green():
    debt = [{"repo": "storefront", "sha": SHA_A}]
    repair = _executor("repair", SHA_A)
    out = _shift(full=_executor("full", SHA_B), repair=repair, debt=debt)
    assert out["debt"] == debt  # чужой SHA долг не снимает
    assert len(repair.calls) == 1  # и зелёным не считается: ищем поломку


def test_red_full_keeps_debt():
    debt = [{"repo": "storefront", "sha": SHA_A}]
    out = _shift(full=_executor("full", SHA_A, result=False), debt=debt)
    assert out["debt"] == debt


# Квитанция знает репозиторий: чужой прогон с тем же SHA не наш зелёный и
# не открывает дорогу боевым шагам; репозиторий сверяется точной строкой.


def _raw_executor(receipt):
    """Исполнитель с заданным ответом: для чужих и неполных квитанций."""
    def run(*args):
        return receipt
    return run


def test_foreign_green_receipt_same_sha_does_not_settle_debt():
    debt = [{"repo": "storefront", "sha": SHA_A}]
    out = _shift(debt=debt, full=_raw_executor(
        {"step": "full", "repo": "backoffice", "sha": SHA_A, "result": True}))
    assert out["debt"] == debt  # чужой репозиторий долг не снимает


def test_receipt_without_repo_does_not_settle_debt():
    debt = [{"repo": "storefront", "sha": SHA_A}]
    out = _shift(debt=debt, full=_raw_executor(
        {"step": "full", "sha": SHA_A, "result": True}))
    assert out["debt"] == debt  # квитанция без репозитория не зелёная


def test_foreign_or_repoless_backup_receipt_blocks_combat_steps():
    for receipt in (
        {"step": "backup", "repo": "backoffice", "sha": SHA_A, "result": True},
        {"step": "backup", "repo": "", "sha": SHA_A, "result": True},
        {"step": "backup", "sha": SHA_A, "result": True},
    ):
        repair = _executor("repair", SHA_A)
        rollback = _executor("rollback", SHA_A)
        out = _shift(backup=_raw_executor(receipt),
                     full=_executor("full", SHA_A, result=False),
                     repair=repair, rollback=rollback)
        assert out["steps"][0]["result"] is not True  # отказ, как без квитанции
        assert repair.calls == []
        assert rollback.calls == []


def test_own_repo_and_sha_receipts_pass_as_before():
    debt = [{"repo": "storefront", "sha": SHA_A}]
    out = _shift(debt=debt,
                 backup=_raw_executor(
                     {"step": "backup", "repo": "storefront", "sha": SHA_A,
                      "result": True}),
                 full=_raw_executor(
                     {"step": "full", "repo": "storefront", "sha": SHA_A,
                      "result": True}))
    assert out["debt"] == []
    assert all(r["result"] is True for r in out["steps"])


# Починка ровно одна попытка.


def test_successful_repair_skips_rollback():
    rollback = _executor("rollback", SHA_A)
    out = _shift(full=_executor("full", SHA_A, result=False),
                 repair=_executor("repair", SHA_A), rollback=rollback)
    assert rollback.calls == []
    assert [r["step"] for r in out["steps"]] == ["backup", "full", "repair", "record"]


def test_repair_tried_once_even_when_rollback_also_fails():
    repair = _executor("repair", SHA_A, result=False)
    rollback = _executor("rollback", SHA_A, result=False)
    out = _shift(full=_executor("full", SHA_A, result=False), repair=repair,
                 rollback=rollback)
    assert len(repair.calls) == 1
    assert len(rollback.calls) == 1
    assert any("откат" in t for t in out["backlog"])


# Исполнитель бросил исключение: смена переживает и идёт по правилам.


def test_backup_executor_exception_is_survived():
    repair = _executor("repair", SHA_A)
    rollback = _executor("rollback", SHA_A)
    out = _shift(backup=_executor("backup", SHA_A, error=RuntimeError("нет места")),
                 full=_executor("full", SHA_A, result=False), repair=repair,
                 rollback=rollback)
    assert repair.calls == []
    assert rollback.calls == []
    first = out["steps"][0]
    assert (first["step"], first["sha"]) == ("backup", SHA_A)
    assert first["result"] is not True


def test_repair_executor_exception_ends_in_rollback():
    repair = _executor("repair", SHA_A, error=ValueError("упал"))
    rollback = _executor("rollback", SHA_A)
    out = _shift(full=_executor("full", SHA_A, result=False), repair=repair,
                 rollback=rollback)
    assert len(repair.calls) == 1
    assert len(rollback.calls) == 1


# Ошибка копии доходит до record даже при зелёном наборе и не затирается
# его успехом: каждый исход шага виден в записи бэклога.


def test_backup_rejection_with_green_full_reaches_record():
    record = _executor("record", SHA_A)
    out = _shift(backup=_executor("backup", SHA_A, result=None),
                 full=_raw_executor(
                     {"step": "full", "repo": "storefront", "sha": SHA_A,
                      "result": True}),
                 record=record)
    (texts, _outcomes) = record.calls[0]
    assert any("копи" in t and "не удалась" in t for t in texts)
    assert any("зелёный" in t for t in texts)  # успех набора тоже на месте


def test_backup_exception_with_green_full_reaches_record():
    record = _executor("record", SHA_A)
    out = _shift(backup=_executor("backup", SHA_A,
                                  error=RuntimeError("места нет")),
                 full=_raw_executor(
                     {"step": "full", "repo": "storefront", "sha": SHA_A,
                      "result": True}),
                 record=record)
    (texts, _outcomes) = record.calls[0]
    assert any("копи" in t and "места нет" in t for t in texts)
    assert any("зелёный" in t for t in texts)


# Режим наблюдения: боевые исполнители не вызываются, сказано что было бы.


def test_observe_is_default_and_calls_nothing_destructive():
    backup = _executor("backup", SHA_A)
    full = _executor("full", SHA_A, result=False)
    repair = _executor("repair", SHA_A)
    rollback = _executor("rollback", SHA_A)
    record = _executor("record", SHA_A)
    out = night_shift.run_shift("storefront", SHA_A, False, backup, full, repair,
                                rollback, record)
    assert out["observe"] is True
    assert repair.calls == []
    assert rollback.calls == []
    assert record.calls == []
    assert len(backup.calls) == 1
    assert len(full.calls) == 1
    assert [r["step"] for r in out["steps"]] == ["backup", "full"]
    assert any("починк" in w for w in out["would"])
    assert out["backlog"]


def test_observe_keeps_debt_and_reports_would_be_actions():
    debt = [{"repo": "storefront", "sha": SHA_A}]
    out = _shift(debt=debt, observe=True)
    assert out["debt"] == debt
    assert any("долг" in w for w in out["would"])


def test_observe_reports_would_be_rollback_for_risky():
    out = _shift(risky=True, full=_executor("full", SHA_A, result=False),
                 observe=True)
    assert any("откат" in w and "починк" in w for w in out["would"])


# Квитанции и запись в бэклог.


def test_every_step_leaves_receipt():
    out = _shift(full=_executor("full", SHA_A, result=False),
                 repair=_executor("repair", SHA_A, result=False))
    assert [r["step"] for r in out["steps"]] == [
        "backup", "full", "repair", "rollback", "record"]
    for r in out["steps"]:
        assert set(r) == {"step", "repo", "sha", "result"}
        assert r["repo"] == "storefront"
        assert r["sha"] == SHA_A


def test_record_receives_outcome_of_every_step_in_shift_order():
    record = _executor("record", SHA_A)
    _shift(record=record)
    _, outcomes = record.calls[0]
    assert outcomes == [
        {"step": "backup", "outcome": "успех"},
        {"step": "full", "outcome": "успех"},
        {"step": "repair", "outcome": "пропуск"},
        {"step": "rollback", "outcome": "пропуск"},
    ]


def test_record_receives_failure_and_skip_outcomes():
    record = _executor("record", SHA_A)
    _shift(full=_executor("full", SHA_A, result=False),
           repair=_executor("repair", SHA_A, result=False), record=record)
    _, outcomes = record.calls[0]
    assert {o["step"]: o["outcome"] for o in outcomes} == {
        "backup": "успех", "full": "отказ",
        "repair": "отказ", "rollback": "успех"}


def test_record_executor_gets_prepared_texts():
    record = _executor("record", SHA_A)
    _shift(full=_executor("full", SHA_A, result=False),
           repair=_executor("repair", SHA_A, result=False), record=record)
    texts, _ = record.calls[0]
    assert texts and all(isinstance(t, str) for t in texts)
    assert any("откат" in t for t in texts)


# Плохой вход отклоняется громко до любого шага.


def test_bad_input_rejected_loudly_before_any_step():
    checks = [
        lambda c: night_shift.run_shift("", SHA_A, False, *c),
        lambda c: night_shift.run_shift("re/po", SHA_A, False, *c),
        lambda c: night_shift.run_shift(None, SHA_A, False, *c),
        lambda c: night_shift.run_shift("storefront", "abc123", False, *c),
        lambda c: night_shift.run_shift("storefront", SHA_A, "рискованно", *c),
        lambda c: night_shift.run_shift("storefront", SHA_A, False, *c, observe="да"),
        lambda c: night_shift.run_shift(
            "storefront", SHA_A, False, *c, debt_entries=[{"repo": "storefront"}]),
        lambda c: night_shift.run_shift("storefront", SHA_A, False, None, *c[1:]),
    ]
    for call in checks:
        crew = [_executor(s, SHA_A) for s in
                ("backup", "full", "repair", "rollback", "record")]
        with pytest.raises(ValueError):
            call(crew)
        assert all(e.calls == [] for e in crew)
