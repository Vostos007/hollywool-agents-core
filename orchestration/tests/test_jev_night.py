"""night: порог ночи 0.9, fail-closed, CLI (--json, пустые строки stdin).

Всё без живой сети: mock-бэкенд и подложный client.backend_ask.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from orchestration.jev import client, night, rules

REPO = Path(__file__).resolve().parent.parent.parent


def _patch_ask(monkeypatch, noul_by_state):
    """Подложный ask: noul по тексту state; заодно пишет состояния в seen."""
    seen = []

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        seen.append(state)
        return ({"night": {"type": "noul", "noul": float(noul_by_state(state))}},
                {"input_tokens": 5, "cost": 0.00001})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    return seen


def _run_cli(argv, stdin_text=None, key_cmd=None):
    env = {k: v for k, v in os.environ.items()
           if k not in ("OPENROUTER_API_KEY", "JEV_BACKEND")}
    if key_cmd is not None:
        env["JEV_KEY_CMD"] = key_cmd
    return subprocess.run([sys.executable, "-m", "orchestration.jev.night", *argv],
                          input=stdin_text, capture_output=True, text=True,
                          cwd=str(REPO), env=env, timeout=60)


def test_mock_backend_marks_all_safe():
    verdicts = night.night_safe(["пересчитать цены в фиде", "дописать тесты на импорт"],
                                backend="mock")
    assert len(verdicts) == 2
    assert all(v.safe is True and v.degraded is False and v.noul == 1.0 for v in verdicts)


def test_line_with_050_is_not_safe_at_night_threshold(monkeypatch):
    """Мутационная цель: NIGHT_THRESHOLD -> 0.4 красит этот тест (0.5 станет safe)."""
    _patch_ask(monkeypatch, lambda state: 0.95 if "первая" in state else 0.5)
    verdicts = night.night_safe(["первая строка", "вторая строка"])
    assert verdicts[0].noul == 0.95 and verdicts[0].safe is True
    assert verdicts[1].noul == 0.5 and verdicts[1].safe is False


def test_one_request_per_line_with_line_as_state(monkeypatch):
    seen = _patch_ask(monkeypatch, lambda state: 1.0)
    lines = ["цена округления", "доки к скрипту", "хук на коммит"]
    verdicts = night.night_safe(lines)
    assert sorted(seen) == sorted(lines)  # seen пишут потоки пула — порядок не гарантирован
    assert [v.line for v in verdicts] == lines  # порядок проверяем по вердиктам, не по seen


def test_jev_unavailable_fails_closed_no_exception(monkeypatch):
    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        raise client.JevUnavailable("нет ключа")

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    verdicts = night.night_safe(["безобидная строка", "ещё одна"])
    assert all(v.safe is False and v.degraded is True and v.noul == 0.0 for v in verdicts)


@pytest.mark.parametrize("answers", [
    {},                                 # пустой ответ
    {"night": {}},                      # нет значения
    {"night": {"type": "noul", "noul": float("nan")}},  # NaN
    {"night": {"type": "noul", "noul": "1.0"}},         # строка
])
def test_incomplete_answer_fails_closed(monkeypatch, answers):
    """Наряд jev-astra-fixes п.2: неполный ответ — safe=False, degraded=True."""
    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        return answers, {"input_tokens": 5, "cost": 0.00001}

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    verdicts = night.night_safe(["строка ночи"])
    assert all(v.safe is False and v.degraded is True and v.noul == 0.0 for v in verdicts)


def test_mock_without_allow_mock_fails_closed(monkeypatch):
    """(-) наряд jev-shared-key п.3: mock без JEV_ALLOW_MOCK=1 — все safe=False,
    degraded=True (mock не рабочее разрешение, ночь зону не расширяет)."""
    monkeypatch.delenv("JEV_ALLOW_MOCK", raising=False)
    verdicts = night.night_safe(["строка ночи"], backend="mock")
    assert all(v.safe is False and v.degraded is True for v in verdicts)


def test_rules_night_has_threshold_and_three_texts():
    assert 0.0 < rules.NIGHT_THRESHOLD <= 1.0
    for key in ("instructions", "true_when", "false_when"):
        value = rules.NIGHT.get(key, "")
        assert isinstance(value, str) and value.strip(), f"пустой текст {key}"
    question = rules.night_question()
    assert set(question) == {"night"}
    assert question["night"]["type"] == "noul"
    for key in ("instructions", "true_when", "false_when"):
        assert question["night"][key] == rules.NIGHT[key]


def test_cli_skips_empty_stdin_lines():
    r = _run_cli(["--json", "--backend", "mock"], stdin_text="alpha\n\n   \nbeta\n")
    assert r.returncode == 0, r.stderr
    verdicts = json.loads(r.stdout)
    assert [v["line"] for v in verdicts] == ["alpha", "beta"]


def test_cli_json_fields_are_line_noul_safe_degraded():
    r = _run_cli(["--json", "--backend", "mock"], stdin_text="строка бэклога\n")
    assert r.returncode == 0, r.stderr
    verdicts = json.loads(r.stdout)
    assert len(verdicts) == 1
    assert set(verdicts[0]) == {"line", "noul", "safe", "degraded"}


def test_cli_table_and_summary_line():
    r = _run_cli(["--backend", "mock"], stdin_text="строка про тесты\nцены и скидки\n")
    assert r.returncode == 0, r.stderr
    out = r.stdout.splitlines()
    assert out[0] == "noul\tsafe\tline"
    assert any(line.startswith("1.00\tTrue\t") for line in out)
    assert "night: 2 безопасно из 2, $0.000000, degraded=False" in r.stdout


def test_cli_no_key_without_mock_is_degraded_but_rc_zero():
    r = _run_cli([], stdin_text="любая строка\n")  # real-бэкенд без ключа
    assert r.returncode == 0, r.stderr
    assert "degraded=True" in r.stdout
    assert "night: 0 безопасно из 1" in r.stdout
    assert "Traceback" not in r.stderr


# Наряд jev-shared-key п.1/8c: флаг --keyed; отказ обёртки — degraded, попыток 1.

def test_cli_keyed_without_wrapper_is_degraded_rc_zero():
    """(-) --keyed, JEV_KEY_CMD="" (нет обёртки): reexec=None, обычный путь без
    ключа — degraded=True, rc 0, трейсбеков нет."""
    r = _run_cli(["--keyed"], stdin_text="любая строка\n", key_cmd="")
    assert r.returncode == 0, r.stderr
    assert "night: 0 безопасно из 1" in r.stdout
    assert "degraded=True" in r.stdout
    assert "Traceback" not in r.stderr


def test_cli_keyed_with_key_in_env_answers_directly(monkeypatch, capsys):
    """(+) --keyed и ключ уже в окружении: reexec не поднимается — вердикты
    из локального прогона (подложный ask), флаг ничего не ломает."""
    import io

    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    calls = []
    monkeypatch.setattr(night.keyed, "reexec_with_key",
                        lambda argv, *, timeout: calls.append(list(argv)))

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        return ({"night": {"type": "noul", "noul": 1.0}}, {"cost": 0.0})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    monkeypatch.setattr(sys, "stdin", io.StringIO("строка ночи\n"))
    rc = night.main(["--json", "--keyed"])
    verdicts = json.loads(capsys.readouterr().out)
    assert rc == 0 and calls == []
    assert verdicts[0]["safe"] is True and verdicts[0]["degraded"] is False


def test_cli_keyed_reexec_prints_child_output(monkeypatch, capsys):
    """(+) --keyed без ключа: один reexec argv без --keyed, stdout дочернего
    напечатан, rc 0; локальный прогон не стартовал (stdin не читался)."""
    import types

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    calls = []
    monkeypatch.setattr(night.keyed, "reexec_with_key",
                        lambda argv, *, timeout: calls.append(
                            {"argv": list(argv), "timeout": timeout})
                        or types.SimpleNamespace(
                            returncode=0, stdout="night: 1 безопасно из 1\n", stderr=""))
    rc = night.main(["--json", "--keyed"])
    assert rc == 0 and len(calls) == 1
    assert calls[0]["argv"] == ["-m", "orchestration.jev.night", "--json"]
    assert calls[0]["timeout"] == 300
    assert capsys.readouterr().out == "night: 1 безопасно из 1\n"


def test_cli_keyed_reexec_failure_notes_reason_and_degrades(monkeypatch, capsys):
    """(-) обёртка rc 2 / пустой stdout: причина в stderr, обычный путь без
    ключа — safe=False degraded=True, второго reexec нет."""
    import io
    import types

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    for rc, stdout, why in ((2, "", "обёртка ключа: rc 2"), (0, "", "ответ обёртки не JSON")):
        monkeypatch.setattr(sys, "stdin", io.StringIO("строка ночи\n"))
        calls = []
        monkeypatch.setattr(night.keyed, "reexec_with_key", lambda argv, *, timeout: (
            calls.append(1) or types.SimpleNamespace(
                returncode=rc, stdout=stdout, stderr="")))
        rc_code = night.main(["--keyed"])
        captured = capsys.readouterr()
        assert rc_code == 0 and len(calls) == 1, why
        assert f"night: {why}, работаю без ключа" in captured.err, why
        assert "night: 0 безопасно из 1" in captured.out, why
        assert "degraded=True" in captured.out, why
