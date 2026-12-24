"""Модель пропала из каталога программы — автоматический подбор её пропускает (23.12.2026: agy
перестал отдавать линейку argon, а замены и ревью продолжали её предлагать)."""
from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402

NOW = time.time()


def _review(monkeypatch, ids, *, error=None, age=60.0):
    stamp = NOW - age
    iso = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    record = {"ids": sorted(ids), "checked_at": iso, "checked_at_epoch": stamp, "error": error, "added": []}
    payload = {"version": hw_run.model_registry().DISCOVERED_VERSION, "checked_at": iso, "checked_at_epoch": stamp,
               "previous_checked_at": None, "runtimes": {"agy": record, "pi": record, "cursor-agent": record}, "probes": {}}
    state = hw_run.model_registry().validate_review(payload, now=NOW)
    monkeypatch.setattr(hw_run.model_registry(), "discovered", lambda now=None: (state, ""))


def test_only_a_fresh_clean_catalog_excludes(monkeypatch):
    gone = lambda: hw_scores.catalog_gone("agy", "google", ("gemini-4-argon-high",), NOW)  # noqa: E731
    _review(monkeypatch, ["gemini-4-neon-high"])
    assert gone()
    assert not hw_scores.catalog_gone("agy", "google", ("gemini-4-argon", "gemini-4-neon-high"), NOW)  # имя уровня есть
    assert not hw_scores.catalog_gone("codex", "openai", ("gpt",), NOW)  # каталог не прочитан
    _review(monkeypatch, ["google/gemini-4-argon-high"])
    assert not gone()  # каталог с провайдером в имени
    for kwargs in ({"ids": []}, {"ids": ["x-1"], "error": "timeout"}, {"ids": ["x-1"], "age": 8 * 86400.0}):
        _review(monkeypatch, **kwargs)
        assert not gone(), kwargs


def test_replacement_and_pick_skip_the_gone_model(monkeypatch):
    monkeypatch.setenv("HW_RUN_ROSTER", str(hw_run.DEFAULT_ROSTER))
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: {})
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **_kw: {"available": False, "accounts": []})
    monkeypatch.setattr(hw_scores, "load_scoring",
                        lambda **_kw: {"fallback": {"large": ["orch-argon-agy", "terra-pi"]}})
    original = hw_run.resolve_plan("glm-pi")
    plan = lambda: hw_run._fallback_plan(original, "large", "implementation", "лимит", records=[], now=NOW)  # noqa: E731
    alive = hw_run.resolve_plan("orch-argon-agy")["resolved_model_id"]
    entries = hw_run._load_roster(Path(hw_run.DEFAULT_ROSTER))["models"]
    entries = hw_run.model_registry().expand_roster({"models": entries})["models"]
    pick = lambda skips: hw_scores.pick_agent_and_effort(  # noqa: E731
        entries, "gemini-pro-orchestrator-argon", "large", records=[], now=NOW, skips=skips)[0]
    terra = "openai-codex/" + hw_run.resolve_plan("terra-pi")["resolved_model_id"]
    _review(monkeypatch, [alive, terra])
    assert plan()["agent"] == "orch-argon-agy" and pick([]) == "orch-argon-agy"
    _review(monkeypatch, ["gemini-4-neon-high", terra])
    found, skips = plan(), []
    assert found["agent"] == "terra-pi"
    assert any("orch-argon-agy" in line and hw_scores.CATALOG_GONE in line for line in found["limit_skips"])
    assert pick(skips) is None and any(hw_scores.CATALOG_GONE in line for line in skips)
    assert hw_run.resolve_plan("orch-argon-agy")["agent"] == "orch-argon-agy"  # явный выбор не блокируется


def test_another_effort_level_in_the_catalog_does_not_save_the_picked_one(monkeypatch):
    """agy отдаёт только -low, а подбор для кода берёт high: запускать нечего."""
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: {})
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **_kw: {"available": False, "accounts": []})
    entry = {"id": "x-agy", "can": ["worker"], "hw_run": {"cli": "agy", "provider": "google", "models": {
        "gemini-4-hydrogen": {"efforts": {"low": "gemini-4-hydrogen-low", "high": "gemini-4-hydrogen-high"}}}}}
    pick = lambda task: hw_scores.pick_agent_and_effort(  # noqa: E731
        [entry], "gemini-4-hydrogen", task, records=[], now=NOW)
    _review(monkeypatch, ["gemini-4-hydrogen-low"])
    assert pick("code") == (None, None) and pick("check") == ("x-agy", "low")
    _review(monkeypatch, ["gemini-4-hydrogen-high"])
    assert pick("code") == ("x-agy", "high")


def test_review_pick_names_the_gone_reviewer(monkeypatch):
    monkeypatch.setenv("HW_RUN_ROSTER", str(hw_run.DEFAULT_ROSTER))
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: {})
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **_kw: {"available": False, "accounts": []})
    refused = {}
    for ids in (["gemini-4-argon-high", "gemini-4-neon-high"], ["gemini-4-neon-high"]):
        _review(monkeypatch, ids)
        (_route, agent), _reason, rejected = hw_scores.pick_reviewer("glm-pi", records=[], now=NOW)
        assert agent != "agy-argon" or "gemini-4-argon-high" in ids
        refused[len(ids)] = {row.get("agent") for row in rejected if row["reason"] == hw_scores.CATALOG_GONE}
    # Каталог в тесте из одного-двух имён, поэтому остальные маршруты agy отсеяны в обоих прогонах.
    assert refused[1] - refused[2] == {"agy-argon"}


@pytest.mark.parametrize("level, picked", [("high", True), ("medium", False)])
def test_risky_review_checks_the_level_it_will_launch(monkeypatch, level, picked):
    """Рискованное ревью запускается уровнем high, обычное — medium: каталог сверяется с планом запуска."""
    monkeypatch.setenv("HW_RUN_ROSTER", str(hw_run.DEFAULT_ROSTER))
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: {})
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **_kw: {"available": False, "accounts": []})
    launched = hw_run.resolve_plan("opus-cursor", task_mode="review", confirmed_only=True)["resolved_model_id"]
    assert launched.endswith("-high")
    _review(monkeypatch, [launched.removesuffix("high") + level])
    real = hw_scores.auth_excluded
    monkeypatch.setattr(hw_scores, "auth_excluded",
                        lambda agent, *a: agent in ("opus-claude", "opus-agy") or real(agent, *a))
    try:
        (_route, agent), _reason, rejected = hw_scores.pick_reviewer("terra-pi", risks=("money",), records=[], now=NOW)
    except hw_scores.ScoresError as exc:
        assert not picked and hw_scores.CATALOG_GONE in str(exc)
        return
    assert (agent == "opus-cursor") is picked
    assert any(r.get("agent") == "opus-cursor" and r["reason"] == hw_scores.CATALOG_GONE for r in rejected) is not picked


@pytest.mark.parametrize("launched", ["low", "medium"])
def test_pick_checks_the_level_the_caller_will_launch(monkeypatch, launched):
    """Лестница premature_finish и `--agent auto --effort X` запускают уровень вызывающего, не подбора."""
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: {})
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **_kw: {"available": False, "accounts": []})
    entry = {"id": "x-agy", "can": ["reviewer"], "hw_run": {"cli": "agy", "provider": "google", "models": {
        "gemini-4-hydrogen": {"efforts": {"low": "gemini-4-hydrogen-low", "medium": "gemini-4-hydrogen-medium"}}}}}
    _review(monkeypatch, ["gemini-4-hydrogen-low"])
    agent, _effort = hw_scores.pick_agent_and_effort(
        [entry], "gemini-4-hydrogen", "check", records=[], now=NOW,
        launch_id=lambda _entry, model: f"{model}-{launched}")
    assert (agent == "x-agy") is (launched == "low")


def test_premature_ladder_compares_the_catalog_with_its_own_plan(monkeypatch):
    seen = {}

    def pick(_entries, model, _task_type, *, launch_id, **_kw):
        seen["checked"] = launch_id({"id": "haiku-cursor"}, model)
        return "haiku-cursor", "low"
    monkeypatch.setattr(hw_scores, "load_scoring", lambda **_kw: {"ladder": {"check": ["first", "second"]}})
    monkeypatch.setattr(hw_scores, "pick_agent_and_effort", pick)
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: {})
    monkeypatch.setattr(hw_run, "_adopt_plan", lambda agent, model, named, **_kw: {
        "agent": agent, "cli": "cursor-agent", "resolved_model_id": f"{model}-medium"})
    monkeypatch.setattr(hw_run, "_monthly_quota_block_reason", lambda *_a: None)
    monkeypatch.setattr(hw_run, "_substitute_allowed", lambda *_a, **_kw: True)
    plan = hw_run._premature_ladder_plan({"agent": "terra-pi", "model_key": "first"}, "check", "review",
                                         records=[], now=NOW)
    assert plan["resolved_model_id"] == seen["checked"] == "second-medium"


def test_auto_with_a_named_effort_checks_that_effort(monkeypatch):
    seen = {}

    def choice(_task_type, *, launch_id, **_kw):
        seen["checked"] = launch_id({"id": "x-agy"}, "m")
        return ("x-agy", "m", "high"), "проба"
    monkeypatch.setattr(hw_scores, "suggest_choice", choice)
    monkeypatch.setattr(hw_run, "resolve_plan", lambda agent, model, effort, **_kw: {"resolved_model_id": f"{model}-{effort}"})
    hw_run._resolve_auto_agent({"task_mode": "implementation", "task_type": "code", "effort": "low"})
    assert seen["checked"] == "m-low"


def test_premature_step_up_skips_a_level_missing_from_the_catalog(monkeypatch):
    monkeypatch.setenv("HW_RUN_ROSTER", str(hw_run.DEFAULT_ROSTER))
    plan = hw_run.resolve_plan("hydrogen-agy")
    levels = plan["efforts"]
    current = next(level for level in levels if hw_run._next_effort_level(levels, level))
    result = {"agent": "hydrogen-agy", "model_key": plan["model_key"], "effort": current}
    step = hw_run._next_effort_level(levels, current)
    _review(monkeypatch, [levels[current], levels[step]])
    assert hw_run._premature_step_up(result) == step
    _review(monkeypatch, [levels[current]])
    assert hw_run._premature_step_up(result) is None


def test_hook_knows_every_program_hw_run_launches():
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "hooks"))
    import no_hidden_agents
    assert set(hw_run.HW_RUN_CLIS) <= no_hidden_agents.AGENT_EXECUTABLES | {"hermes"}
