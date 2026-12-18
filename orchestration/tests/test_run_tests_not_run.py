"""run_tests.py: ожидание слота tests, истёкшее по таймауту (rc 124), — NOT-RUN, а не падение тестов;
код возврата не меняется (красный шаг не превращается в зелёный). status показывает ёмкость CI-job."""
import runpy
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO / ".github" / "checks" / "run_tests.py"


@pytest.fixture()
def hwp(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "orchestration"))
    monkeypatch.chdir(REPO)
    import hw_permit
    monkeypatch.setitem(hw_permit.SLOTS, "tests", hw_permit.SLOTS["tests"])
    return hw_permit


def _run(hwp, monkeypatch, rc, tmp_path, admission=None):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(hwp, "run_result",
                        lambda kind, cmd, **kw: (rc, bool(admission if admission is not None else rc == 124)))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    return exc.value.code, summary


def test_slot_wait_timeout_is_labelled_not_run_and_stays_red(hwp, monkeypatch, tmp_path, capsys):
    code, summary = _run(hwp, monkeypatch, 124, tmp_path)
    err = capsys.readouterr().err
    assert code == 124  # не нулевой: ложной зелени нет
    assert "NOT-RUN" in err and "pytest не запускался" in err
    assert "NOT-RUN" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("rc", [0, 1, 2])
def test_real_test_results_are_not_labelled_not_run(hwp, monkeypatch, tmp_path, capsys, rc):
    code, summary = _run(hwp, monkeypatch, rc, tmp_path)
    assert code == rc
    assert "NOT-RUN" not in capsys.readouterr().err
    assert "NOT-RUN" not in summary.read_text(encoding="utf-8")


def test_ci_job_capacity_is_single_sourced(hwp, monkeypatch, tmp_path):
    """Ёмкость CI-job одна, SLOTS['tests']: run_tests её не сужает и не расширяет."""
    before = dict(hwp.SLOTS)
    _run(hwp, monkeypatch, 0, tmp_path)
    assert hwp.SLOTS == before
    assert hwp.SLOTS["tests"] == 3
    assert not hasattr(hwp, "CI_JOB_SLOTS")
    assert 'SLOTS["tests"]' not in SCRIPT.read_text(encoding="utf-8").split('"""', 2)[2]


def test_ci_runs_canon_stop_regressions(hwp, monkeypatch):
    calls = []
    monkeypatch.setattr(hwp, "run_result", lambda kind, cmd, **kw: (calls.append(cmd) or 0, False))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert exc.value.code == 0
    assert "tests" in calls[0][4:]


def test_pytest_own_exit_124_is_not_labelled_not_run(hwp, monkeypatch, tmp_path, capsys):
    """124 самих тестов (pytest уже запущен), не таймаут admission: обычный красный, без NOT-RUN."""
    code, summary = _run(hwp, monkeypatch, 124, tmp_path, admission=False)
    assert code == 124
    assert "NOT-RUN" not in capsys.readouterr().err
    assert "NOT-RUN" not in summary.read_text(encoding="utf-8")


# Слот занят этим вызовом (fd не None): вложенный/чужой слот идёт другим путём, без новой сессии.
OWNED_FD = 987654


def _fake_child_tree(rc, before=None):
    """Заглушка запуска команды: ребёнок сразу завершён кодом rc, группа пуста."""
    def factory(*a, **k):
        if before:
            before(*a, **k)
        return rc, True
    return factory


def _stub_run(hwp, monkeypatch, rc):
    monkeypatch.setattr(hwp, "acquire", lambda *a, **k: (OWNED_FD, 0))
    monkeypatch.setattr(hwp, "release", lambda *a, **k: None)
    monkeypatch.setattr(hwp, "_run_child_tree", _fake_child_tree(rc))


def _deny(hwp, monkeypatch):
    def boom(*a, **k):
        raise hwp.PermitTimeout("ждали")
    monkeypatch.setattr(hwp, "acquire", boom)


def test_run_result_distinguishes_admission_timeout_from_command_124(hwp, monkeypatch):
    _deny(hwp, monkeypatch)
    assert hwp.run_result("tests", ["true"], timeout_s=1) == (124, True)
    assert hwp.cmd_run("tests", ["true"], timeout_s=1) == 124  # int-API совместим
    _stub_run(hwp, monkeypatch, 124)
    assert hwp.run_result("tests", ["x"]) == (124, False)
    assert hwp.cmd_run("tests", ["x"]) == 124


def test_nested_timeout_of_other_call_does_not_mark_running_command_not_run(hwp, monkeypatch):
    """Внешний вызов уже запустил команду (rc 124); вложенный вызов внутри неё получил timeout слота."""
    monkeypatch.setattr(hwp, "acquire", lambda *a, **k: (OWNED_FD, 0))
    monkeypatch.setattr(hwp, "release", lambda *a, **k: None)
    inner = []

    def transport(*a, **k):
        def boom(*a2, **k2):
            raise hwp.PermitTimeout("ждали")
        monkeypatch.setattr(hwp, "acquire", boom)
        inner.append(hwp.run_result("tests", ["inner"], timeout_s=1))

    monkeypatch.setattr(hwp, "_run_child_tree", _fake_child_tree(124, before=transport))
    assert hwp.run_result("tests", ["outer"]) == (124, False)
    assert inner == [(124, True)]


def test_summary_write_oserror_keeps_original_rc(hwp, monkeypatch, tmp_path, capsys):
    """GITHUB_STEP_SUMMARY указывает на каталог → open падает OSError; rc 124 остаётся, NOT-RUN в stderr."""
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path))
    monkeypatch.setattr(hwp, "run_result", lambda kind, cmd, **kw: (124, True))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    err = capsys.readouterr().err
    assert exc.value.code == 124
    assert "NOT-RUN" in err and "GITHUB_STEP_SUMMARY не записан" in err


@pytest.mark.parametrize("gha,expected", [("true", 3000), (None, 600)])
def test_slot_wait_is_longer_in_ci_than_locally(hwp, monkeypatch, gha, expected):
    """CI ждёт слот дольше (очередь PR на одном слоте), локальный гейт — прежние 600 с под потолком G1."""
    if gha is None:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    else:
        monkeypatch.setenv("GITHUB_ACTIONS", gha)
    seen = {}
    monkeypatch.setattr(hwp, "run_result", lambda kind, cmd, **kw: (seen.update(kw), (0, False))[1])
    with pytest.raises(SystemExit):
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert seen["timeout_s"] == expected


def _run_timed(hwp, monkeypatch, tmp_path, rc, admission, stats_out):
    """run_result-заглушка заполняет stats так же, как настоящий (wait_s, run_s)."""
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    def fake(kind, cmd, **kw):
        kw["stats"].update(stats_out)
        return rc, admission

    monkeypatch.setattr(hwp, "run_result", fake)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    return exc.value.code, summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("rc,outcome", [(0, "прошёл"), (1, "красный (rc 1)"), (124, "красный (rc 124)")])
def test_step_reports_slot_wait_and_pytest_time_separately(hwp, monkeypatch, tmp_path, capsys, rc, outcome):
    """#650: 46:58 очереди и 25:34 pytest видны раздельно; код возврата прежний."""
    code, text = _run_timed(hwp, monkeypatch, tmp_path, rc, False, {"wait_s": 2818.4, "run_s": 1534.9})
    out = capsys.readouterr().out
    assert code == rc
    assert "| 46:58 | 25:34 | " + outcome + " |" in text
    assert "ожидание hw_permit 46:58; pytest 25:34; исход " + outcome in out


def test_not_run_reports_wait_and_no_pytest_time(hwp, monkeypatch, tmp_path, capsys):
    code, text = _run_timed(hwp, monkeypatch, tmp_path, 124, True, {"wait_s": 3000.2})
    assert code == 124
    assert "### NOT-RUN" in text
    assert "| 50:00 | не запускался | NOT-RUN" in text


def test_missing_measurement_is_said_not_invented(hwp, monkeypatch, tmp_path, capsys):
    code, text = _run_timed(hwp, monkeypatch, tmp_path, 0, False, {})
    assert code == 0
    assert "| не замерено | не замерено | прошёл |" in text


def test_real_run_result_fills_wait_and_run_stats(hwp, monkeypatch):
    """Источник цифр: настоящий run_result пишет wait_s и run_s в переданный stats."""
    _stub_run(hwp, monkeypatch, 0)
    stats = {}
    assert hwp.run_result("tests", ["x"], stats=stats) == (0, False)
    assert stats["wait_s"] >= 0 and stats["run_s"] >= 0
    _deny(hwp, monkeypatch)
    stats = {}
    assert hwp.run_result("tests", ["x"], timeout_s=1, stats=stats) == (124, True)
    assert stats["wait_s"] >= 0 and "run_s" not in stats
