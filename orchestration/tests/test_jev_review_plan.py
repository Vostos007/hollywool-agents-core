"""План проверки из сита (наряд agents-jev-led-review, obj1+obj3).

Фикстуры — реконструкция в формате relay из настоящих диффов полос 21–22.09
(numstat, пути ханков и отпечаток входа настоящие; очки сита иллюстративные —
JEV.md старых полос стёрт вместе с .agent/): light = prev-rev (roster grok),
focused = prev-rev (verdict-screen obj2), full = prev-rev (dossier). Живой сети
нет: глубина — через подложный depth_ask; живой замер вопроса —
fixtures/review_plan/recorded_depth.json.
"""
import json
import types
from pathlib import Path

from orchestration.jev import review_plan, rules
from orchestration.jev.client import JevUnavailable

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "review_plan"


def fixture(name):
    base = FIXTURES / name
    return base / "JEV.md", base / "RESULT.md", base / "diffstat.txt"


def test_three_fixtures_give_three_modes():
    """(+) Один режим на фикстуру: light / focused / full."""
    assert review_plan.plan(*fixture("light")).mode == "light"
    assert review_plan.plan(*fixture("focused")).mode == "focused"
    assert review_plan.plan(*fixture("full")).mode == "full"


def test_budgets_and_reasons():
    """(+) Бюджеты в секундах: light 60, focused 180, full 600."""
    light = review_plan.plan(*fixture("light"))
    assert light.budget_minutes == 60 and not light.hunks and not light.degraded
    focused = review_plan.plan(*fixture("focused"))
    assert focused.budget_minutes == 180 and len(focused.hunks) == 2
    assert "глубину решило правило" in focused.reason  # без depth_ask — правило
    full = review_plan.plan(*fixture("full"))
    assert full.budget_minutes == 600 and "0.91" in full.reason


def test_hunks_sorted_by_score_and_skip_lists_clean_files():
    """(+) Ханки по убыванию скора; skip — чистые файлы из diffstat."""
    focused = review_plan.plan(*fixture("focused"))
    scores = [h[3] for h in focused.hunks]
    assert scores == sorted(scores, reverse=True) == [0.80, 0.72]
    assert focused.hunks[0][:3] == ("orchestration/jev/verdict_screen.py", "1,90", "correctness")
    assert focused.skip == ["manifest.yaml"]


def test_must_run_comes_from_the_reproduce_line():
    """(+) must_run — команда брифа из Reproduce, не выдумка планировщика."""
    assert review_plan.plan(*fixture("light")).must_run == [
        "python3 -m pytest orchestration/tests/test_lane_start_roster.py -q -p no:cacheprovider"
    ]
    assert review_plan.plan(*fixture("focused")).must_run == [
        "python3 -m pytest orchestration/tests/test_jev_verdict_screen.py -q -p no:cacheprovider"
    ]


def test_mutation_score_above_threshold_flips_focused_to_full(tmp_path):
    """(+) Мутация G4: 0.80 → 0.90 в focused-фикстуре — режим full."""
    jev, result, stat = fixture("focused")
    mutated = tmp_path / "JEV.md"
    mutated.write_text(jev.read_text(encoding="utf-8").replace("correctness\t0.80", "correctness\t0.90"),
                       encoding="utf-8")
    assert review_plan.plan(mutated, result, stat).mode == "full"


def test_degraded_sieve_is_fail_closed_full(tmp_path):
    """(−) degraded=True: проверяющий читает всё (fail-closed)."""
    jev, result, stat = fixture("focused")
    degraded = tmp_path / "JEV.md"
    degraded.write_text(jev.read_text(encoding="utf-8").replace("degraded=False", "degraded=True"),
                        encoding="utf-8")
    plan_ = review_plan.plan(degraded, result, stat)
    assert plan_.mode == "full" and plan_.degraded
    assert plan_.reason == "сито недоступно — полная проверка"


def test_missing_jev_md_is_fail_closed_full(tmp_path):
    """(−) Нет JEV.md: тоже full, доставка не ломается."""
    _, result, stat = fixture("light")
    plan_ = review_plan.plan(tmp_path / "JEV.md", result, stat)
    assert plan_.mode == "full" and plan_.degraded


def test_clean_diff_on_a_sensitive_path_is_not_light(tmp_path):
    """(−) 0 подозрительных, но путь из SENSITIVE_PATH_PATTERNS — не light."""
    jev, result, _ = fixture("light")
    stat = tmp_path / "diffstat.txt"
    stat.write_text("3\t0\tshopware/pricing.py\n", encoding="utf-8")
    assert review_plan.plan(jev, result, stat).mode == "full"


def test_depth_ask_true_escalates_to_full():
    """(+) REVIEW_DEPTH ≥ 0.7 при ханке 0.70–0.85 — полный обход модуля."""
    plan_ = review_plan.plan(*fixture("focused"), depth_ask=lambda state: 0.9)
    assert plan_.mode == "full" and "REVIEW_DEPTH 0.90" in plan_.reason


def test_depth_ask_false_keeps_focused():
    """(+) REVIEW_DEPTH < 0.7 — точечной проверки хватит."""
    plan_ = review_plan.plan(*fixture("focused"), depth_ask=lambda state: 0.3)
    assert plan_.mode == "focused" and "хватит ханков" in plan_.reason


def test_depth_ask_unavailable_stays_focused():
    """(−) Без ключа — ответ правила (fail-closed в сторону focused)."""
    def ask(state):
        raise JevUnavailable("OPENROUTER_API_KEY не задан")
    plan_ = review_plan.plan(*fixture("focused"), depth_ask=ask)
    assert plan_.mode == "focused" and "глубину решило правило" in plan_.reason


def test_review_depth_question_shape_and_threshold():
    """(+) Вопрос obj3: один noul, порог 0.7, true_when из наряда дословно."""
    assert rules.REVIEW_DEPTH_THRESHOLD == 0.7
    assert rules.REVIEW_DEPTH["true_when"] == "the flagged hunks need a full read of the surrounding module"
    for key in ("instructions", "true_when", "false_when"):
        assert rules.REVIEW_DEPTH[key].strip()
    question = rules.review_depth_question()
    assert set(question) == {"review_depth"} and question["review_depth"]["type"] == "noul"




def test_cli_json_returns_the_fixture_mode(capsys):
    """(+) G3 в процессе: rc 0 и режим в JSON для каждой фикстуры."""
    for name, mode in (("light", "light"), ("focused", "focused"), ("full", "full")):
        jev, result, _ = fixture(name)
        assert review_plan.main([str(jev), str(result), "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["mode"] == mode


def _result_with_reproduce(tmp_path, command):
    result = tmp_path / "RESULT.md"
    result.write_text(
        "## Acceptance attempt 1\n\n- Outcome: READY-MERGE\n"
        "- Outcome evidence: verified\n"
        f"- Reproduce: `{command}`\n",
        encoding="utf-8",
    )
    return result


def _numstat(tmp_path, *rows):
    stat = tmp_path / "diffstat.txt"
    stat.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return stat


def test_directory_gate_narrows_to_changed_tests_and_names_coordinator(tmp_path):
    jev, _, _ = fixture("focused")
    result = _result_with_reproduce(
        tmp_path, "python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider"
    )
    stat = _numstat(
        tmp_path,
        "2\t1\tsrc/core.py",
        "20\t0\torchestration/tests/test_review.py",
        "8\t1\tinstall/tests/test_install.py",
    )
    plan = review_plan.plan(jev, result, stat)
    assert plan.must_run == [
        "python3 -m pytest orchestration/tests/test_review.py install/tests/test_install.py "
        "-q -p no:cacheprovider"
    ]
    assert "полный набор один раз в обязательном CI" in plan.reason


def test_directory_gate_without_changed_tests_and_ruff_are_unchanged(tmp_path):
    jev, _, _ = fixture("focused")
    result = _result_with_reproduce(
        tmp_path, "python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider"
    )
    stat = _numstat(tmp_path, "2\t1\tsrc/core.py")
    plan = review_plan.plan(jev, result, stat)
    assert plan.must_run == [
        "python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider"
    ]
    assert "полный набор один раз в обязательном CI" not in plan.reason

    ruff = _result_with_reproduce(tmp_path, "ruff check orchestration")
    assert review_plan.plan(jev, ruff, stat).must_run == ["ruff check orchestration"]


def test_narrowing_keeps_python_prefix_and_ignore_flag(tmp_path):
    jev, _, _ = fixture("focused")
    result = _result_with_reproduce(
        tmp_path,
        ".venv/bin/python -m pytest tests/unit -q --ignore tests/unit/test_slow.py",
    )
    stat = _numstat(tmp_path, "1\t0\ttests/unit/test_fast.py")
    assert review_plan.plan(jev, result, stat).must_run == [
        ".venv/bin/python -m pytest tests/unit/test_fast.py -q "
        "--ignore tests/unit/test_slow.py -p no:cacheprovider"
    ]


def test_test_and_doc_lines_do_not_make_production_diff_full(tmp_path):
    jev, _, _ = fixture("focused")
    result = _result_with_reproduce(tmp_path, "ruff check src")
    stat = _numstat(
        tmp_path,
        "400\t400\torchestration/tests/test_large.py",
        "10\t10\tdocs/guide.md",
        "60\t51\tsrc/core.py",
    )
    plan = review_plan.plan(jev, result, stat)
    assert plan.mode == "focused"
    assert "orchestration/tests/test_large.py" in plan.skip
    assert "docs/guide.md" in plan.skip


def test_cli_git_fallback_excludes_test_and_doc_lines(tmp_path, monkeypatch, capsys):
    jev_fixture, _, _ = fixture("focused")
    jev = tmp_path / "JEV.md"
    result = _result_with_reproduce(tmp_path, "ruff check src")
    jev.write_text(jev_fixture.read_text(encoding="utf-8"), encoding="utf-8")
    numstat = (
        "400\t400\torchestration/tests/test_large.py\n"
        "10\t10\tdocs/guide.md\n"
        "60\t51\tsrc/core.py\n"
    )
    monkeypatch.setattr(
        review_plan.subprocess, "run",
        lambda *args, **kwargs: types.SimpleNamespace(returncode=0, stdout=numstat),
    )

    assert review_plan.main([str(jev), str(result), "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["mode"] == "focused"
    assert "дифф 111 строк" in plan["reason"]


def test_cli_prints_light_budget_in_seconds(capsys):
    """G3: человекочитаемый план называет бюджет light в секундах."""
    jev, result, stat = fixture("light")
    assert review_plan.main([str(jev), str(result), str(stat)]) == 0
    assert "≤ 60 с" in capsys.readouterr().out


# Наряд «Починить ключ» (владелец 27.09): plan() зовут в процессе relay/lane
# напрямую с depth_ask=real_depth_ask, где ключа Jev нет — один reexec CLI
# review_plan с ключом вместо fail-closed фолбэка «PI_TYPESAFE_API_KEY не задан».

def test_no_key_with_prefix_runs_one_keyed_reexec_and_adopts_child_plan(monkeypatch):
    """(+) нет ключа, есть префикс: один дочерний запуск, план — из его JSON,
    фолбэка (JevUnavailable) нет."""
    jev, result, stat = fixture("focused")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("PI_TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    monkeypatch.setattr(review_plan.keyed, "has_key", lambda: False)
    monkeypatch.setattr(review_plan.keyed, "key_prefix", lambda: ["hw-secrets", "run", "--"])
    child_plan = {
        "mode": "full", "hunks": [["orchestration/jev/verdict_screen.py", "1,90",
                                   "correctness", 0.80]],
        "must_run": ["python3 -m pytest orchestration/tests/test_jev_verdict_screen.py "
                     "-q -p no:cacheprovider"],
        "skip": ["manifest.yaml"], "budget_minutes": 600,
        "reason": "2 подозр. ханка ниже 0.85, дифф 162 строк; Jev REVIEW_DEPTH 0.90 — "
                  "полный обход модуля",
        "degraded": False,
    }
    calls = []

    def fake_reexec(argv, *, timeout):
        calls.append({"argv": list(argv), "timeout": timeout})
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(child_plan), stderr="")

    monkeypatch.setattr(review_plan.keyed, "reexec_with_key", fake_reexec)
    plan_ = review_plan.plan(jev, result, stat, depth_ask=review_plan.real_depth_ask)
    assert len(calls) == 1
    argv = calls[0]["argv"]
    assert argv[:4] == ["-m", "orchestration.jev.review_plan", str(jev), str(result)]
    assert "--json" in argv and "--ask-depth" in argv
    assert json.loads(argv[4]) == {
        "lines": 162, "files": ["manifest.yaml", "orchestration/jev/verdict_screen.py",
                                "orchestration/lane_relay.py"]}
    assert plan_.mode == "full" and "Jev REVIEW_DEPTH 0.90" in plan_.reason
    assert plan_.hunks[0] == ("orchestration/jev/verdict_screen.py", "1,90", "correctness", 0.80)


def test_no_prefix_keeps_previous_fallback(monkeypatch):
    """(-) без префикса: reexec не поднимается, фолбэк как раньше."""
    jev, result, stat = fixture("focused")
    monkeypatch.setattr(review_plan.keyed, "has_key", lambda: False)
    monkeypatch.setattr(review_plan.keyed, "key_prefix", lambda: [])
    calls = []
    monkeypatch.setattr(review_plan.keyed, "reexec_with_key",
                        lambda argv, *, timeout: calls.append(1))

    def ask(state):
        raise JevUnavailable("PI_TYPESAFE_API_KEY не задан")

    plan_ = review_plan.plan(jev, result, stat, depth_ask=ask)
    assert calls == []
    assert plan_.mode == "focused" and "глубину решило правило" in plan_.reason


def test_child_reexec_failure_falls_back_to_depth_ask(monkeypatch):
    """(-) дочерний процесс упал (rc≠0/пустой stdout): фолбэк как раньше."""
    jev, result, stat = fixture("focused")
    monkeypatch.setenv("JEV_BACKEND", "real")
    monkeypatch.setattr(review_plan.keyed, "has_key", lambda: False)
    monkeypatch.setattr(review_plan.keyed, "key_prefix", lambda: ["hw-secrets", "run", "--"])

    def fake_real_depth_ask(state, backend=None):
        raise JevUnavailable("PI_TYPESAFE_API_KEY не задан")

    monkeypatch.setattr(review_plan, "real_depth_ask", fake_real_depth_ask)
    calls = []

    def fake_reexec(argv, *, timeout):
        calls.append(1)
        return types.SimpleNamespace(returncode=1, stdout="", stderr="boom")

    monkeypatch.setattr(review_plan.keyed, "reexec_with_key", fake_reexec)
    plan_ = review_plan.plan(jev, result, stat, depth_ask=review_plan.real_depth_ask)
    assert len(calls) == 1
    assert plan_.mode == "focused" and "глубину решило правило" in plan_.reason


def test_key_already_in_env_skips_reexec(monkeypatch):
    """(-) ключ уже в окружении процесса: дочернего запуска нет."""
    jev, result, stat = fixture("focused")
    monkeypatch.setattr(review_plan.keyed, "has_key", lambda: True)
    calls = []
    monkeypatch.setattr(review_plan.keyed, "reexec_with_key",
                        lambda argv, *, timeout: calls.append(1))
    monkeypatch.setattr(review_plan, "real_depth_ask", lambda state, backend=None: 0.9)
    plan_ = review_plan.plan(jev, result, stat, depth_ask=review_plan.real_depth_ask)
    assert calls == []
    assert plan_.mode == "full"
