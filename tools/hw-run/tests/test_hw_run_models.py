"""Availability is visible before a task is started, without launching a program."""

import json

import pytest
import yaml

from test_hw_run import env, plain_env  # noqa: F401
import hw_run


def test_models_reports_registry_and_roster_routes(env, monkeypatch, tmp_path, capsys):
    roster = tmp_path / "availability-roster.yaml"
    roster.write_text(yaml.safe_dump({"models": [{"id": "worker", "hw_run": {
        "cli": "pi", "provider": "provider", "default_model": "ready",
        "models": {"ready": {"efforts": {"low": "low"}}, "off": {"efforts": {}},
                   "paid": {"efforts": {}}, "unknown": {"efforts": {}},
                   "wrong-runtime": {"efforts": {}}}}}]}))
    registry = tmp_path / "availability-models.yaml"
    registry.write_text(yaml.safe_dump({"models": {
        "ready": {"runtimes": ["pi"]},
        "off": {"runtimes": ["pi"], "status": "disabled", "disabled_reason": "maintenance"},
        "paid": {"runtimes": ["pi"], "cost": "paid"},
        "extra": {"runtimes": ["pi"]},
        "wrong-runtime": {"runtimes": ["agy"]},
        "extra-paid": {"runtimes": ["pi"], "cost": "paid"},
        "extra-off": {"runtimes": ["pi"], "status": "disabled", "disabled_reason": "off"},
        "extra-wrong-runtime": {"runtimes": ["agy"]},
    }}))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("started a process"))
    assert hw_run.main(["models", "--agent", "worker", "--json"]) == 0
    rows = {r["model"]: r for r in json.loads(capsys.readouterr().out)["models"]}
    assert rows["ready"]["available"] and rows["ready"]["efforts"] == ["low"]
    assert not rows["off"]["available"] and "maintenance" in rows["off"]["reason"]
    assert not rows["paid"]["available"] and rows["paid"]["paid"]
    assert set(rows) == {"ready", "off", "paid", "unknown", "wrong-runtime"}
    for row in rows.values():
        assert "--add" not in str(row) and "--enable" not in str(row)
    assert hw_run.main(["models", "--agent", "worker", "--all", "--json"]) == 0
    rows = {r["model"]: r for r in json.loads(capsys.readouterr().out)["models"]}
    assert rows["extra"]["available"] and not rows["extra"]["in_roster"]
    assert "high" in rows["extra"]["efforts"]
    assert "вне списка агента" in rows["extra"]["status"]
    assert rows["extra"]["provider"] == "provider"
    assert set(rows) == {"ready", "off", "paid", "unknown", "wrong-runtime", "extra"}
    assert hw_run.list_jobs() == []


def test_models_shows_agent_without_hw_run(env, monkeypatch, tmp_path, capsys):
    roster = tmp_path / "roster.yaml"
    roster.write_text(yaml.safe_dump({"models": [{"id": "sol", "launch": "codex"}]}))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    assert hw_run.main(["models", "--agent", "sol", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["models"]
    assert len(rows) == 1 and rows[0]["model"] is None
    assert not rows[0]["available"] and "нет блока hw_run" in rows[0]["reason"]


def test_models_reports_registry_refusal_for_luna(env, monkeypatch, tmp_path, capsys):
    roster = tmp_path / "roster.yaml"
    roster.write_text(yaml.safe_dump({"models": [{"id": "luna-pi", "hw_run": {
        "cli": "pi", "provider": "provider", "default_model": "luna",
        "models": {"luna": {"efforts": {"low": "low"}}}}}]}))
    registry = tmp_path / "models.yaml"
    registry.write_text(yaml.safe_dump({"models": {"luna": {"runtimes": ["pi"], "cost": "paid"}}}))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    with pytest.raises(hw_run.HwRunError) as refusal:
        hw_run._resolve_plan("luna-pi", "luna")
    assert hw_run.main(["models", "--agent", "luna-pi", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)["models"][0]
    assert not row["available"] and str(refusal.value) in row["reason"]


def test_unknown_model_refusal_suggests_available_model_without_launch(env, monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: started.append(a))
    with pytest.raises(hw_run.HwRunError) as info:
        hw_run.run_task("glm-pi", "hello", model="unknown-probe", workdir=tmp_path)
    assert "unknown-probe" in str(info.value) and "glm-5.3-flash" in str(info.value)
    assert not started and hw_run.list_jobs() == []


@pytest.mark.parametrize("hw_run_block, detail", [
    (["invalid"], "блок hw_run не словарь"),
    ({"cli": "pi", "provider": "prov", "default_model": "mdl", "models": ["invalid"]},
     "models не словарь"),
    ({"cli": "pi", "provider": "prov", "default_model": "mdl", "models": {"mdl": ["high"]}},
     "спецификация модели mdl не словарь"),
])
def test_corrupted_roster_record_refuses_in_task_and_does_not_crash_models(
        env, monkeypatch, tmp_path, capsys, hw_run_block, detail):
    """Пробы Codex: испорченная запись roster.yaml даёт в task отказ с кодом 2 и понятной
    причиной, а hw-run models не падает: агент с испорченной записью помечен,
    остальные агенты выводятся."""
    roster = tmp_path / "corrupted-roster.yaml"
    roster.write_text(yaml.safe_dump({"models": [
        {"id": "healthy", "hw_run": {"cli": "pi", "provider": "prov", "default_model": "mdl",
                                      "models": {"mdl": {"efforts": {}}}}},
        {"id": "broken", "hw_run": hw_run_block},
    ]}))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("started a process"))

    assert hw_run.main(["task", "--agent", "broken", "--workdir", str(tmp_path), "hello"]) == 2
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["status"] == "refused"
    assert f"roster.yaml: broken: {detail}" in verdict["reason"]
    assert "internal_error" not in verdict["reason"]
    assert hw_run.list_jobs() == []

    assert hw_run.main(["models", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["models"]
    broken_rows = [r for r in rows if r["agent"] == "broken"]
    assert len(broken_rows) == 1 and broken_rows[0]["model"] is None
    assert not broken_rows[0]["available"]
    assert "испорченная запись" in broken_rows[0]["reason"] and detail in broken_rows[0]["reason"]
    assert any(r["agent"] == "healthy" for r in rows)

    assert hw_run.main(["models"]) == 0
    assert "broken | недоступна: испорченная запись" in capsys.readouterr().out

    assert hw_run.main(["models", "--agent", "broken", "--json"]) == 2
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["status"] == "refused" and f"roster.yaml: broken: {detail}" in verdict["reason"]

    plan = hw_run.resolve_plan("healthy")  # испорченная запись соседа не мешает здоровому агенту
    assert plan["agent"] == "healthy" and hw_run.list_jobs() == []


@pytest.mark.parametrize("disabled", [False, True])
@pytest.mark.parametrize("as_json", [False, True])
def test_models_variant_refusal_has_no_registry_edit_hints(env, monkeypatch, tmp_path, capsys, disabled, as_json):
    roster = tmp_path / "variant-roster.yaml"
    roster.write_text(yaml.safe_dump({"models": [{"id": "worker", "hw_run": {
        "cli": "agy", "default_model": "base", "models": {"base": {
            "efforts": {"high": "base-high"}, "default_effort": "high"}}}}]}))
    catalog = {"base": {"runtimes": ["agy"]}}
    if disabled:
        catalog["base-high"] = {"runtimes": ["agy"], "status": "disabled", "disabled_reason": "maintenance"}
    registry = tmp_path / "variant-models.yaml"
    registry.write_text(yaml.safe_dump({"models": catalog}))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    assert hw_run.main(["models", "--agent", "worker"] + (["--json"] if as_json else [])) == 0
    output = capsys.readouterr().out
    assert "--add" not in output and "--enable" not in output
    if as_json:
        row = json.loads(output)["models"][0]
        assert not row["available"] and row["efforts"] == []
        reason = row["reason"]
    else:
        assert "недоступна:" in output
        reason = output
    assert "base-high" in reason
    assert ("maintenance" if disabled else "неизвестная модель") in reason


def test_task_refuses_non_map_efforts_without_internal_error(env, monkeypatch, tmp_path, capsys):
    roster = tmp_path / "malformed-roster.yaml"
    roster.write_text(yaml.safe_dump({"models": [{"id": "worker", "hw_run": {
        "cli": "pi", "provider": "provider", "default_model": "mdl",
        "models": {"mdl": {"efforts": ["high"]}}}}]}))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("started a process"))
    assert hw_run.main(["task", "--agent", "worker", "--workdir", str(tmp_path), "hello"]) == 2
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["status"] == "refused"
    assert "efforts of mdl is not a map" in verdict["reason"]
    assert "internal_error" not in verdict["reason"]
    assert hw_run.list_jobs() == []


def test_refused_effort_offers_only_usable_levels(env):
    with pytest.raises(hw_run.HwRunError) as info:
        hw_run.resolve_plan("glm-pi", "glm-5.3-flash", "ultra")
    assert "glm-5.3-flash" in str(info.value)
    assert "low" in str(info.value) and "high" in str(info.value)


def test_roster_parse_cache_sees_edits_and_is_not_shared(env, monkeypatch, tmp_path):
    """Кэш разбора roster.yaml (ускорение `models --all`): правка файла видна сразу,
    а изменение полученной записи не портит следующую."""
    roster = tmp_path / "roster.yaml"
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    roster.write_text(yaml.safe_dump({"models": [{"id": "sol", "launch": "codex"}]}))
    first = hw_run.roster_entry("sol")
    assert first["launch"] == "codex"
    first["launch"] = "changed"
    assert hw_run.roster_entry("sol")["launch"] == "codex"
    roster.write_text(yaml.safe_dump({"models": [{"id": "sol", "launch": "pi"}]}))
    assert hw_run.roster_entry("sol")["launch"] == "pi"


def test_registry_parse_cache_sees_edits():
    model_registry = hw_run.model_registry()
    assert model_registry._safe_load("a: 1\n") == {"a": 1}
    data = model_registry._safe_load("a: [1]\n")
    data["a"].append(2)
    assert model_registry._safe_load("a: [1]\n") == {"a": [1]}
    assert model_registry._safe_load("a: 2\n") == {"a": 2}


@pytest.mark.parametrize("all_models", [False, True])
def test_family_agent_lists_its_family_models(monkeypatch, capsys, all_models):
    """Codex 30.10: агент с `family:` (terra-pi) давал пустой список, а при --all его же
    модели шли как «вне списка агента». Семейство раскрывается, как при запуске."""
    monkeypatch.delenv("HW_RUN_ROSTER", raising=False)
    monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
    args = ["models", "--agent", "terra-pi", "--json"] + (["--all"] if all_models else [])
    assert hw_run.main(args) == 0
    rows = json.loads(capsys.readouterr().out)["models"]
    own = [r for r in rows if r["model"] == hw_run.resolve_plan("terra-pi")["model_key"]]
    assert own and own[0]["in_roster"] and own[0]["available"] and own[0]["efforts"]


def test_family_agent_refusal_hint_names_family_models(monkeypatch):
    monkeypatch.delenv("HW_RUN_ROSTER", raising=False)
    monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
    with pytest.raises(hw_run.HwRunError) as exc:
        hw_run.resolve_plan("terra-pi", "nosuch-model")
    assert "доступные модели и уровни: нет" not in str(exc.value)
    assert hw_run.resolve_plan("terra-pi")["model_key"] in str(exc.value)
