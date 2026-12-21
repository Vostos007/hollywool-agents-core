"""Regressions for skill_route review; no network or live cache."""
import json
import os
import subprocess
import sys

import pytest

from orchestration.jev import client, rules, skill_route, skill_route_eval


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(skill_route, "_cache_path", lambda: tmp_path / "cache.json")
    monkeypatch.setattr(skill_route, "PATHS", {})


def test_later_batch_need_is_not_discarded(monkeypatch):
    monkeypatch.setattr(skill_route, "BATCH_MAX", 1)
    monkeypatch.setattr(skill_route, "_seed_order", lambda names, prompt: names)

    def ask(role, prompt, questions, **kwargs):
        if "recheck" in questions:
            return {"recheck": {"choice": "later", "probabilities": {"later": 1.0}},
                    "fits_later": {"type": "noul", "noul": 1.0}}, {}
        name = next(iter(questions["skill_route"]["criteria"]))
        return {"skill_route": {"probabilities": {name: 1.0}},
                "need_skill": {"type": "noul", "noul": 0.1 if name == "first" else 0.9}}, {}

    from orchestration.jev import registry
    monkeypatch.setattr(registry, "ask", ask)
    result = skill_route.route("Audit this website for SEO problems", {"first": "x", "later": "SEO"})
    assert result.top == [("later", 1.0)]
    assert result.need == 0.9


def test_seed_is_stable_across_interpreters():
    code = "from orchestration.jev.skill_route import _seed_order; print(_seed_order([str(i) for i in range(300)], 'audit this website'))"
    outputs = [subprocess.check_output([sys.executable, "-c", code],
               env={**os.environ, "PYTHONHASHSEED": seed}, text=True) for seed in ("1", "2")]
    assert outputs[0] == outputs[1]


def test_cache_tracks_stage_two_body_and_rules(monkeypatch, tmp_path):
    md = tmp_path / "SKILL.md"
    md.write_text("first instructions")
    skill_route.PATHS["seo"] = md
    roster = {"seo": "same short description"}
    first = skill_route._cache_key("audit this website", roster)
    md.write_text("different instructions")
    second = skill_route._cache_key("audit this website", roster)
    assert first != second
    monkeypatch.setattr(rules, "SKILL_ROUTE_RECHECK", {"instructions": "different policy"})
    assert second != skill_route._cache_key("audit this website", roster)


def test_requests_share_one_deadline(monkeypatch):
    from orchestration.jev import registry
    clock = [0.0]
    budgets = []
    monkeypatch.setattr(skill_route.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(skill_route, "BATCH_MAX", 1)

    def ask(role, prompt, questions, **kwargs):
        budgets.append(kwargs["timeout"])
        clock[0] += 2.0
        if "recheck" in questions:
            name = next(iter(questions["recheck"]["criteria"]))
            return {"recheck": {"choice": name, "probabilities": {name: 1.0}},
                    f"fits_{name}": {"type": "noul", "noul": 1.0}}, {}
        name = next(iter(questions["skill_route"]["criteria"]))
        return {"skill_route": {"probabilities": {name: 1.0}},
                "need_skill": {"type": "noul", "noul": 1.0}}, {}

    monkeypatch.setattr(registry, "ask", ask)
    skill_route.route("Audit this website for SEO problems", {"a": "a", "b": "b"})
    assert budgets == [5.0, 3.0, 1.0]
    budgets.clear()
    clock[0] = 0.0
    result = skill_route.route("Another website SEO audit request", {str(i): "x" for i in range(4)})
    assert result.degraded and len(budgets) == 3


@pytest.mark.parametrize("payload", [[], {"key": {"ts": "broken"}},
                                    {"key": {"ts": 1e20, "top": None}},
                                    {"key": {"ts": 1e20, "top": [["seo", "bad"]]}},
                                    {"key": {"ts": 1e20, "need": "bad"}}])
def test_corrupt_cache_is_a_miss(payload):
    skill_route._cache_path().write_text(json.dumps(payload))
    assert skill_route._cache_read("key") is None


def test_single_winner_eval_does_not_claim_top_three(monkeypatch, tmp_path):
    (tmp_path / "prompts.jsonl").write_text(json.dumps({"prompt": "SEO audit", "expected": ["seo"]}) + "\n")
    monkeypatch.setattr(skill_route_eval, "_row_for", lambda p, e, **kw:
                        skill_route_eval.Row(p, e, "seo", [("seo", 1.0)]))
    result = skill_route_eval.run(tmp_path)
    assert result["hit1"] == 1
    assert "hit3" not in result


def test_cache_key_separates_mock_from_real():
    """(-) mock-ответ не подменяет real: бэкенд входит в ключ кэша (review P1)."""
    roster = {"seo": "x"}
    assert skill_route._cache_key("audit this website", roster, "mock") != \
        skill_route._cache_key("audit this website", roster, "real")


