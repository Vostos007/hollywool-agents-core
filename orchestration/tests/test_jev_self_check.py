"""self_check: критерии ## Objective против диффа (наряд jev-pi-work, Objective 3/6).

Всё на backend mock или monkeypatch client.backend_ask — живой сети нет.
"""
import json
import types

import pytest

from orchestration.jev import client, rules, self_check

BRIEF = (
    "# Наряд\n\n"
    "## Objective\n\n"
    "1. Первый критерий.\n"
    "2. Второй критерий,\n   продолжение строки.\n"
    "3. Третий критерий.\n"
    "## Сдача\n\nсдача ниже\n"
)
DIFF = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new\n"


def _track(monkeypatch, answers=None, error=None):
    calls = []
    queue = list(answers or [])

    def fake(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        calls.append({"state": state, "questions": questions, "timeout": timeout})
        if error is not None:
            raise error
        item = queue.pop(0) if queue else ({"criterion": {"type": "score", "score": 10}}, {})
        return item if isinstance(item, tuple) else item

    monkeypatch.setattr(client, "backend_ask", fake)
    return calls


def test_parse_criteria_numbers_and_continuation():
    """Нумерованные пункты с продолжением строки, до следующего раздела."""
    assert self_check.parse_criteria(BRIEF) == [
        (1, "Первый критерий."),
        (2, "Второй критерий, продолжение строки."),
        (3, "Третий критерий."),
    ]


def test_parse_criteria_without_section():
    assert self_check.parse_criteria("# без Objective") == []


def test_three_criteria_mock_gives_three_rows():
    """(+) наряд с 3 критериями в mock: 3 строки, все ok (score=9, верх шкалы, >= 6)."""
    rows = self_check.self_check(BRIEF, DIFF, backend="mock")
    assert [r.n for r in rows] == [1, 2, 3]
    assert all(r.ok for r in rows) and all(r.score == 9 for r in rows)
    assert not any(r.degraded for r in rows)


def test_one_score_request_per_criterion(monkeypatch):
    """На каждый критерий — ровно один запрос; state содержит критерий и дифф."""
    calls = _track(monkeypatch)
    self_check.self_check(BRIEF, DIFF)
    assert len(calls) == 3
    assert calls[0]["state"].startswith("criterion 1: Первый критерий.")
    assert calls[2]["state"].startswith("criterion 3: Третий критерий.")
    assert DIFF in calls[0]["state"]
    assert calls[0]["questions"] == rules.self_check_question()


def test_low_score_marks_not_ok(monkeypatch):
    """(-) балл 3 < SELF_CHECK_THRESHOLD=6: ok=False — это и блокирует сдачу."""
    _track(monkeypatch, answers=[({"criterion": {"type": "score", "score": 3}}, {})])
    rows = self_check.self_check(BRIEF, DIFF)
    assert rows[0].ok is False and rows[0].score == 3


def test_long_diff_is_trimmed_to_24000(monkeypatch):
    """(-) дифф > 24 000 символов режется до первых 24 000 с пометкой об обрезке."""
    calls = _track(monkeypatch)
    long_diff = "x" * 30000
    self_check.self_check(BRIEF, long_diff)
    state = calls[0]["state"]
    assert "дифф обрезан: показаны первые 24000 из 30000 символов" in state
    payload = state.split("diff:\n", 1)[1]
    assert len(payload) == 24000 + len("\n...[дифф обрезан: показаны первые 24000 из 30000 символов]")


def test_short_diff_not_trimmed(monkeypatch):
    calls = _track(monkeypatch)
    self_check.self_check(BRIEF, DIFF)
    assert "дифф обрезан" not in calls[0]["state"]


def test_unavailable_jev_fails_open(monkeypatch):
    """(-) недоступность: все ok=True, degraded=True (сдача не запирается)."""
    _track(monkeypatch, error=client.JevUnavailable("нет ключа"))
    rows = self_check.self_check(BRIEF, DIFF)
    assert [r.n for r in rows] == [1, 2, 3]
    assert all(r.ok for r in rows) and all(r.degraded for r in rows)
    assert all(r.score is None for r in rows)


@pytest.mark.parametrize("answers", [
    {},                                     # пустой ответ
    {"criterion": {}},                      # нет значения
    {"criterion": {"type": "score", "score": float("nan")}},  # NaN
    {"criterion": {"type": "score", "score": "7"}},           # строка
])
def test_incomplete_answer_fails_open_degraded(monkeypatch, answers):
    """Наряд jev-astra-fixes п.2: неполный ответ — все ok=True, degraded=True."""
    _track(monkeypatch, answers=[(answers, {})] * 3)
    rows = self_check.self_check(BRIEF, DIFF)
    assert [r.n for r in rows] == [1, 2, 3]
    assert all(r.ok and r.degraded and r.score is None for r in rows)


def test_self_check_question_scale():
    """Вопрос — один score 0–10, порог 6 на месте."""
    question = rules.self_check_question()
    assert set(question) == {"criterion"}
    assert question["criterion"]["type"] == "score"
    # живая проба 19.09: сервер отвергает min/max (400 «criteria: expected array»),
    # шкала — criteria, не больше 10 ступеней (400 «Too many score levels»), балл 0–9 = индекс
    assert "min" not in question["criterion"] and "max" not in question["criterion"]
    assert 7 <= len(question["criterion"]["criteria"]) <= 10
    assert rules.SELF_CHECK_THRESHOLD == 6


def test_cli_table_and_summary_line(tmp_path, capsys):
    """CLI: таблица «критерий, балл, ok» и строка «self-check: K из N ниже порога»."""
    brief = tmp_path / "НАРЯД.md"
    diff = tmp_path / "d.diff"
    brief.write_text(BRIEF, encoding="utf-8")
    diff.write_text(DIFF, encoding="utf-8")
    rc = self_check.main(["--brief", str(brief), "--diff", str(diff), "--backend", "mock"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.splitlines()[0] == "критерий\tбалл\tok"
    assert "1\t9.0\tok" in out
    assert "self-check: 0 из 3 ниже порога" in out


def test_cli_json_lists_everything(tmp_path, capsys):
    brief = tmp_path / "НАРЯД.md"
    diff = tmp_path / "d.diff"
    brief.write_text(BRIEF, encoding="utf-8")
    diff.write_text(DIFF, encoding="utf-8")
    rc = self_check.main(
        ["--brief", str(brief), "--diff", str(diff), "--json", "--backend", "mock"])
    rows = json.loads(capsys.readouterr().out)
    assert rc == 0 and [r["n"] for r in rows] == [1, 2, 3]
    assert all(r["ok"] for r in rows)


def test_mock_without_allow_mock_fails_open_degraded(monkeypatch):
    """(-) наряд jev-shared-key п.3: mock без JEV_ALLOW_MOCK=1 — все ok=True,
    degraded=True (mock не рабочее разрешение, самопроверка не запирает сдачу)."""
    monkeypatch.delenv("JEV_ALLOW_MOCK", raising=False)
    rows = self_check.self_check(BRIEF, DIFF, backend="mock")
    assert [r.n for r in rows] == [1, 2, 3]
    assert all(r.ok and r.degraded and r.score is None for r in rows)


def test_cli_reports_below_threshold_and_degraded(tmp_path, monkeypatch, capsys):
    brief = tmp_path / "НАРЯД.md"
    diff = tmp_path / "d.diff"
    brief.write_text(BRIEF, encoding="utf-8")
    diff.write_text(DIFF, encoding="utf-8")
    # без --keyed: CLI не должен никуда ходить — ключа нет, reexec выключен
    # (наряд jev-shared-key: reexec — только явный флаг)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    calls = []
    monkeypatch.setattr(self_check.keyed, "reexec_with_key",
                        lambda argv, *, timeout: calls.append(list(argv)))
    _track(monkeypatch, answers=[({"criterion": {"type": "score", "score": 2}}, {})] * 3)
    rc = self_check.main(["--brief", str(brief), "--diff", str(diff)])
    out = capsys.readouterr().out
    assert rc == 0 and calls == []
    assert "self-check: 3 из 3 ниже порога" in out
    _track(monkeypatch, error=client.JevUnavailable("нет"))
    rc = self_check.main(["--brief", str(brief), "--diff", str(diff)])
    assert "self-check: 0 из 3 ниже порога, degraded=True" in capsys.readouterr().out
    assert rc == 0


# Наряд jev-shared-key п.1: --keyed -> единая keyed.reexec_with_key, stdin насквозь.

def _patch_reexec(monkeypatch, *, rc=0, stdout="критерий\tбалл\tok\n"):
    calls = []

    def fake(argv, *, timeout):
        calls.append({"argv": list(argv), "timeout": timeout})
        return types.SimpleNamespace(returncode=rc, stdout=stdout, stderr="")

    monkeypatch.setattr(self_check.keyed, "reexec_with_key", fake)
    return calls


def test_cli_keyed_reexec_prints_child_output(monkeypatch, capsys):
    """(+) --keyed без ключа: один reexec с исходным argv, stdout дочернего
    напечатан как есть, rc 0, локальный прогон не стартовал."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    calls = _patch_reexec(monkeypatch)
    rc = self_check.main(["--brief", "НАРЯД.md", "--diff", "-", "--json", "--keyed"])
    assert rc == 0 and len(calls) == 1
    assert calls[0]["argv"] == ["-m", "orchestration.jev.self_check",
                                "--brief", "НАРЯД.md", "--diff", "-", "--json", "--keyed"]
    assert calls[0]["timeout"] == 300
    assert capsys.readouterr().out.startswith("критерий\tбалл\tok")


def test_cli_keyed_reexec_failure_notes_reason_and_degrades(tmp_path, monkeypatch, capsys):
    """(-) обёртка rc 2 / пустой stdout: причина в stderr, работа без ключа —
    все ok=True degraded=True, второго reexec нет."""
    brief = tmp_path / "НАРЯД.md"
    diff = tmp_path / "d.diff"
    brief.write_text(BRIEF, encoding="utf-8")
    diff.write_text(DIFF, encoding="utf-8")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    for rc, stdout, why in ((2, "", "обёртка ключа: rc 2"), (0, "", "ответ обёртки не JSON")):
        calls = _patch_reexec(monkeypatch, rc=rc, stdout=stdout)
        rc_code = self_check.main(
            ["--brief", str(brief), "--diff", str(diff), "--json", "--keyed"])
        captured = capsys.readouterr()
        assert rc_code == 0 and len(calls) == 1, why
        assert f"self-check: {why}, работаю без ключа" in captured.err, why
        rows = json.loads(captured.out)
        assert all(r["ok"] and r["degraded"] for r in rows), why


def test_cli_degraded_row_never_says_ok(tmp_path, monkeypatch, capsys):
    """Наряд relay-thread-gate obj.5: degraded=True — в строке критерия
    «проверка не состоялась», а не «ok»; rc и сводка не тронуты."""
    brief = tmp_path / "НАРЯД.md"
    diff = tmp_path / "d.diff"
    brief.write_text(BRIEF, encoding="utf-8")
    diff.write_text(DIFF, encoding="utf-8")
    monkeypatch.delenv("JEV_ALLOW_MOCK", raising=False)
    rc = self_check.main(["--brief", str(brief), "--diff", str(diff), "--backend", "mock"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "проверка не состоялась" in out
    assert "\t-\tok\n" not in out
    assert "degraded=True" in out
