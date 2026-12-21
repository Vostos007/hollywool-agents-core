"""Сито вердикта проверяющего (наряд agents-jev-verdict-screen).

Вопрос VERDICT_EVIDENCE, адаптер screen_verdict/CLI, recorded-замер настоящих
вердиктов 21.09. Сито в relay снято вместе с relay (28.10). Всё без живой сети, кроме
fixture-замера (3 платных прогона наряда,
fixtures/verdict_screen/recorded.json): mock-бэкенд и подложные screen’ы.
Мутация expect-метки в recorded.json красит recorded-тест (гейт G4).
"""
import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

from orchestration.jev import client, rules, verdict_screen

REPO = Path(__file__).resolve().parent.parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "verdict_screen"


# --- вопрос ---

def test_verdict_evidence_question_is_one_noul_with_threshold():
    assert rules.VERDICT_EVIDENCE_THRESHOLD == 0.7
    for key in ("instructions", "true_when", "false_when"):
        assert rules.VERDICT_EVIDENCE[key].strip()
    question = rules.verdict_evidence_question()
    assert set(question) == {"verdict_evidence"}
    asked = question["verdict_evidence"]
    assert asked["type"] == "noul"
    for key in ("instructions", "true_when", "false_when"):
        assert asked[key] == rules.VERDICT_EVIDENCE[key]


# --- screen_verdict ---

def _answers(noul):
    return ({"verdict_evidence": {"type": "noul", "noul": noul}},
            {"cost": 0.000013, "input_tokens": 313})


def test_screen_verdict_maps_noul_to_evidenced(monkeypatch):
    monkeypatch.setattr(client, "backend_ask",
                        lambda state, questions, **k: _answers(0.95))
    verdict = verdict_screen.screen_verdict("## Итог: ПРИНЯТО (attempt 1, HEAD abc)")
    assert (verdict.noul, verdict.evidenced, verdict.degraded) == (0.95, True, False)
    assert verdict.cost_usd == 0.000013
    monkeypatch.setattr(client, "backend_ask",
                        lambda state, questions, **k: _answers(0.5))
    verdict = verdict_screen.screen_verdict("## Итог: ПРИНЯТО (attempt 1, HEAD abc)")
    assert (verdict.evidenced, verdict.degraded) == (False, False)


def test_screen_verdict_fails_closed_without_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)

    def forbidden(state, questions, **k):
        raise client.JevUnavailable("OPENROUTER_API_KEY не задан")

    monkeypatch.setattr(client, "backend_ask", forbidden)
    verdict = verdict_screen.screen_verdict("## Итог: ПРИНЯТО (attempt 1, HEAD abc)")
    assert (verdict.evidenced, verdict.degraded) == (False, True)
    assert verdict.noul == 0.0


def test_empty_verdict_needs_no_request(monkeypatch):
    def forbidden(state, questions, **k):
        raise AssertionError("пустой вердикт не должен доходить до Jev")

    monkeypatch.setattr(client, "backend_ask", forbidden)
    verdict = verdict_screen.screen_verdict("  \n")
    assert (verdict.evidenced, verdict.degraded) == (False, False)


def test_mock_backend_marks_evidenced():
    verdict = verdict_screen.screen_verdict("## Итог: ПРИНЯТО (attempt 1)", backend="mock")
    assert (verdict.noul, verdict.evidenced, verdict.degraded) == (1.0, True, False)


# --- CLI ---

def _run_cli(argv, env_extra=None):
    env = {k: v for k, v in os.environ.items()
           if k not in ("OPENROUTER_API_KEY", "JEV_BACKEND")}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-m", "orchestration.jev.verdict_screen", *argv],
                          capture_output=True, text=True, check=False,
                          cwd=str(REPO), env=env, timeout=120)


def test_cli_mock_json_verdict_fields(tmp_path):
    path = tmp_path / "verdict_evidenced.md"
    path.write_text("## Итог: ПРИНЯТО (attempt 1, HEAD 0000001)\nГейты: pytest ok.\n", encoding="utf-8")
    r = _run_cli([str(path), "--backend", "mock", "--json"], {"JEV_ALLOW_MOCK": "1"})
    assert r.returncode == 0, r.stderr
    verdict = json.loads(r.stdout)
    assert set(verdict) == {"noul", "evidenced", "degraded", "reason", "cost_usd"}
    assert (verdict["evidenced"], verdict["degraded"]) == (True, False)


def test_cli_mock_table_and_footer(tmp_path):
    path = tmp_path / "verdict_stripped.md"
    path.write_text("## Итог: ПРИНЯТО (attempt 1)\nБез замеров.\n", encoding="utf-8")
    r = _run_cli([str(path), "--backend", "mock"], {"JEV_ALLOW_MOCK": "1"})
    assert r.returncode == 0, r.stderr
    assert re.search(r"verdict_screen: evidenced=(True|False), noul=[\d.]+, "
                     r"\$[\d.]+, degraded=(True|False)", r.stdout), r.stdout


def test_cli_no_key_is_degraded_rc_zero(tmp_path):
    path = tmp_path / "verdict.md"
    path.write_text("## Итог: ПРИНЯТО (attempt 1, HEAD 0000001)\n", encoding="utf-8")
    r = _run_cli([str(path), "--json"])
    assert r.returncode == 0, r.stderr
    verdict = json.loads(r.stdout)
    assert (verdict["evidenced"], verdict["degraded"]) == (False, True)
    assert "Traceback" not in r.stderr


def test_cli_keyed_without_wrapper_degrades(tmp_path):
    path = tmp_path / "verdict.md"
    path.write_text("## Итог: ПРИНЯТО (attempt 1, HEAD 0000001)\n", encoding="utf-8")
    r = _run_cli([str(path), "--keyed"], {"JEV_KEY_CMD": "", "JEV_KEYED": ""})
    assert r.returncode == 0, r.stderr
    assert "degraded=True" in r.stdout and "evidenced=False" in r.stdout
    assert "Traceback" not in r.stderr


def test_cli_missing_file_is_degraded_rc_zero():
    r = _run_cli([str(FIXTURES / "нет-такого.md"), "--json"])
    assert r.returncode == 0, r.stderr
    verdict = json.loads(r.stdout)
    assert (verdict["evidenced"], verdict["degraded"]) == (False, True)
