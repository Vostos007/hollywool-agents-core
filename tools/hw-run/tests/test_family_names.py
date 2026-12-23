"""Names, family updates and speed admission. No provider tasks."""
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run
import hw_scores
from test_hw_run import env, plain_env, fake, read  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))


def test_new_name_runs_fake_pi_and_records_requested_model(env, source, tmp_path):
    fake(env, "pi", '''
        echo '{"type":"message_end","message":{"role":"assistant","model":"glm-5.3-flash","thinkingLevel":"high","content":[{"type":"text","text":"ok"}]}}'
        echo '{"type":"agent_end"}'
    ''')
    # правка, не review: glm-flash — «НИКОГДА не проверяющий», режим review её не запускает (30.11)
    result = hw_run.run_task("glm-flash-pi", "hi", timeout_s=10, start_timeout_s=5,
                             task_mode="implementation", workdir=tmp_path)
    assert result["status"] == "ok" and result["effort_match"] is True
    argv = read(Path(result["job_dir"]), "command.json")["argv"]
    assert argv[argv.index("--model") + 1] == "glm-5.3-flash"
    assert argv[argv.index("--provider") + 1] == "zai-coding-cn"


def test_new_name_and_legacy_alias_have_same_argv(source, capsys):
    new = hw_run.resolve_plan("terra-pi")
    old = hw_run.resolve_plan("terra")
    assert hw_run.argv_for(new, "hi") == hw_run.argv_for(old, "hi")
    assert "имя устарело, используй terra-pi" in capsys.readouterr().err


def test_glm_default_changes_but_explicit_flash_keeps_argv(source, capsys):
    assert hw_run.resolve_plan("glm-pi")["resolved_model_id"] == "glm-5.3"
    assert capsys.readouterr().err == (
        "hw-run warning: glm-pi: модель по умолчанию теперь glm-5.3 "
        "(раньше glm-5.3-flash); для Flash используй glm-flash-pi\n"
    )
    plan = hw_run.resolve_plan("glm-pi", "glm-5.3-flash")
    assert capsys.readouterr().err == ""
    argv = hw_run.argv_for(plan, "hi")
    assert argv[argv.index("--model") + 1] == "glm-5.3-flash"
    assert argv[argv.index("--provider") + 1] == "zai-coding-cn"
    assert argv[argv.index("--thinking") + 1] == "high"  # умолчание #664: high, не max из models.yaml


def test_glm_family_rides_54_on_opencode2_pi_stays_53(source):
    # Решение владельца 23.11.2026: семейство glm следует за 5.4 через OC2; в pi glm-5.4 нет,
    # поэтому рецепт pi закреплён на glm-5.3; legacy {glm-flash} и семейство glm-flash не менялись.
    oc = hw_run.resolve_plan("glm-oc", fast_ok=True)
    assert oc["model_key"] == "zai-coding-plan/glm-5.4"
    assert oc["resolved_model_id"] == "zai-coding-plan/glm-5.4"
    assert oc["efforts"] == {"low": "low", "high": "high", "max": "max"}
    assert oc["requested_effort"] == "high" and oc["native_effort_token"] == "high"
    pi = hw_run.resolve_plan("glm-pi")
    assert pi["model_key"] == "glm-5.3"
    assert pi["resolved_model_id"] == "glm-5.3"
    assert pi["requested_effort"] == "high" and pi["native_effort_token"] == "high"  # #664: не max из models.yaml
    assert hw_run.resolve_plan("glm-flash-oc", fast_ok=True)["resolved_model_id"] == "zai-coding-plan/glm-5.3-flash"
    assert hw_run.resolve_plan("glm-flash-pi")["resolved_model_id"] == "glm-5.3-flash"


def test_glm_oc_keeps_explicit_53_and_scores_old_jobs(source, tmp_path, monkeypatch):
    # Возврат Codex (круг 2, 23.11.2026): после перехода latest на 5.4 прежняя модель
    # zai-coding-plan/glm-5.3 остаётся явно выбираемой у glm-oc (уровни low/high/max,
    # умолчание семейства — {latest} = 5.4), и старое задание glm-oc на 5.3 оценивается:
    # связка agent/model/effort есть в текущем roster. Квитанции подменяются во временный
    # jobs, состояние — в temp XDG_STATE_HOME (autouse): живой ~/.local/state не пишется.
    plan = hw_run.resolve_plan("glm-oc", "zai-coding-plan/glm-5.3", effort="max")
    assert plan["resolved_model_id"] == "zai-coding-plan/glm-5.3"
    assert plan["requested_effort"] == "max"
    assert hw_run.resolve_plan("glm-oc", fast_ok=True)["resolved_model_id"] == "zai-coding-plan/glm-5.4"
    jobs = tmp_path / "jobs"
    monkeypatch.setenv("HW_RUN_JOBS", str(jobs))
    job = jobs / "glm53-legacy-job"
    job.mkdir(parents=True)
    receipt = {"agent": "glm-oc", "model_key": "zai-coding-plan/glm-5.3", "requested_model": None,
               "resolved_model_id": "zai-coding-plan/glm-5.3", "effort": "max", "task_type": "code"}
    (job / "result.json").write_text(json.dumps(receipt))
    (job / "request.json").write_text(json.dumps(receipt))
    verdict = hw_scores.cmd_score("glm53-legacy-job", "accept")
    assert verdict["agent"] == "glm-oc" and verdict["model"] == "zai-coding-plan/glm-5.3"
    assert verdict["effort"] == "max" and verdict["verdict"] == "accept"


@pytest.mark.parametrize("agent", ["agy", "agy-argon"])
def test_agy_name_exceptions_do_not_warn(source, capsys, agent):
    hw_run.resolve_plan(agent)
    assert capsys.readouterr().err == ""


def test_latest_update_changes_native_argv(source, tmp_path, monkeypatch):
    registry = yaml.safe_load((ROOT / "models.yaml").read_text())
    registry["families"]["terra"]["latest"] = "synthetic-terra-next"
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(registry))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    for agent, expected in [("terra-pi", "synthetic-terra-next"),
                            ("terra-oc-fst", "openai/synthetic-terra-next-fast")]:
        plan = hw_run.resolve_plan(agent, fast_ok=True)
        assert plan["resolved_model_id"] == expected
        # умолчание #664: уровень high (там, где он есть в efforts), вариант едет в id opencode2
        assert expected in hw_run.argv_for(plan, "hi") or expected + "#high" in hw_run.argv_for(plan, "hi")


@pytest.mark.parametrize("agent,expected", [
    ("sol-oc", "openai/gpt-6.2-sol"),
    ("sol-oc-fst", "openai/gpt-6.2-sol-fast"),
    ("sol-oc-ufst", "openai/gpt-6.2-sol-ultrafast"),
    ("astra-oc", "openai/gpt-6.2-astra"),
    ("astra-oc-fst", "openai/gpt-6.2-astra-fast"),
    ("astra-oc-ufst", "openai/gpt-6.2-astra-ultrafast"),
])
def test_sol_and_astra_opencode2_recipes_ride_on_62(source, agent, expected):
    # 18.11.2026: семейства перешли на 6.2; скорости fast и ultrafast едут на новом id.
    plan = hw_run.resolve_plan(agent, fast_ok=True)
    assert plan["resolved_model_id"] == expected


def test_sol_and_astra_latest_is_62_and_previous_ids_stay_explicit(source):
    assert hw_run.resolve_plan("sol-pi")["resolved_model_id"] == "gpt-6.2-sol"
    assert hw_run.resolve_plan("astra-pi")["resolved_model_id"] == "gpt-6.2-astra"
    # прежние id остаются совместимыми явными ключами рецептов pi и opencode2
    assert hw_run.resolve_plan("sol-pi", "gpt-6.1-sol")["resolved_model_id"] == "gpt-6.1-sol"
    assert hw_run.resolve_plan("sol-oc", "openai/gpt-6.1-sol")["resolved_model_id"] == "openai/gpt-6.1-sol"
    assert hw_run.resolve_plan("astra-pi", "gpt-6-astra")["resolved_model_id"] == "gpt-6-astra"
    assert hw_run.resolve_plan("astra-oc", "openai/gpt-6-astra")["resolved_model_id"] == "openai/gpt-6-astra"


@pytest.mark.parametrize("agent,expected", [
    ("sol", "gpt-6.2-sol"), ("astra", "gpt-6.2-astra"), ("terra", "gpt-6.1-terra"),
])
def test_panel_launch_matches_proof_and_family_latest(agent, expected):
    import shlex
    roster = yaml.safe_load((ROOT / "roster.yaml").read_text())
    registry = yaml.safe_load((ROOT / "models.yaml").read_text())
    entry = next(item for item in roster["models"] if item["id"] == agent)
    argv = shlex.split(entry["launch"])
    assert argv[0] == ("pi" if agent == "terra" else "codex")
    if agent == "terra":
        assert argv[argv.index("--provider") + 1] == "openai-codex"
    assert argv[argv.index("--model") + 1] == entry["proof"] == registry["families"][agent]["latest"] == expected


@pytest.mark.parametrize("name", ["sol-oc-fst", "sol-oc-ufst", "astra-oc-fst", "astra-oc-ufst"])
def test_speed_refuses_before_any_side_effect(source, name, monkeypatch, tmp_path):
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **kw: pytest.fail("started provider"))
    monkeypatch.setattr(hw_run, "jobs_root", lambda: pytest.fail("opened state"))
    with pytest.raises(hw_run.HwRunError, match=f"{name}: быстрый режим тратит много токенов; включается только по прямому слову владельца — добавь --fast-ok"):
        hw_run.run_task(name, "hi", workdir=tmp_path)


def test_no_unavailable_speed_entries(source):
    for name in ("luna-oc-ufst", "terra-oc-ufst"):
        with pytest.raises(hw_run.HwRunError, match="unknown agent"):
            hw_run.resolve_plan(name)


def test_new_names_reject_off_family_override_but_alias_keeps_it(source):
    with pytest.raises(hw_run.HwRunError, match="outside.*family"):
        hw_run.resolve_plan("terra-pi", "glm-5.3-flash")
    assert hw_run.resolve_plan("terra", "glm-5.3-flash")["resolved_model_id"] == "glm-5.3-flash"


def test_explicit_glm_nonflash_keeps_legacy_runtime_override_effort(source, capsys):
    plan = hw_run.resolve_plan("glm-pi", "glm-5.3")
    assert capsys.readouterr().err == ""
    assert plan["resolved_model_id"] == "glm-5.3"
    assert plan["native_effort_token"] is None
    assert "--thinking" not in hw_run.argv_for(plan, "hi")


def test_cursor_auto(source):
    plan = hw_run.resolve_plan("auto-cursor")
    assert plan["resolved_model_id"] == "auto"
    assert hw_run.resolve_plan("cursor-auto")["resolved_model_id"] == "auto"


def test_hydrogen_agy_levels_ride_on_model_id(source):
    assert hw_run.resolve_plan("hydrogen-agy")["resolved_model_id"] == "gemini-4-hydrogen-high"
    for level in ("low", "medium", "high", "xhigh"):
        plan = hw_run.resolve_plan("hydrogen-agy", None, level)
        argv = hw_run.argv_for(plan, "hi")
        assert argv[argv.index("--model") + 1] == f"gemini-4-hydrogen-{level}"
    with pytest.raises(hw_run.HwRunError, match="no automatic substitution"):
        hw_run.resolve_plan("hydrogen-agy", None, "max")


def test_orchestrator_agy_takes_no_level(source):
    plan = hw_run.resolve_plan("orch-argon-agy")
    argv = hw_run.argv_for(plan, "hi")
    assert argv[argv.index("--model") + 1] == "gemini-pro-orchestrator-argon"
    compat = hw_run.resolve_plan("orch-argon-agy", "gemini-pro-orchestrator-g1-pro")
    assert compat["resolved_model_id"] == "gemini-pro-orchestrator-g1-pro"
    with pytest.raises(hw_run.HwRunError, match="accepts no effort levels"):
        hw_run.resolve_plan("orch-argon-agy", None, "high")


def test_wave_c_agy_models_and_claude_on_agy(source):
    assert hw_run.resolve_plan("gemini-4-neon")["resolved_model_id"] == "gemini-4-neon-high"
    assert hw_run.resolve_plan("gemini-4-neon", None, "xhigh")["resolved_model_id"] == "gemini-4-neon-xhigh"
    assert hw_run.resolve_plan("gemini-4-carbon")["resolved_model_id"] == "gemini-4-carbon-high"
    assert hw_run.resolve_plan("orch-neon-agy")["resolved_model_id"] == "gemini-pro-orchestrator-neon"
    assert hw_run.resolve_plan("orch-carbon-agy")["resolved_model_id"] == "gemini-pro-orchestrator"
    assert hw_run.resolve_plan("opus-agy")["resolved_model_id"] == "claude-opus-5-5-high"
    assert hw_run.resolve_plan("opus-agy", None, "low")["resolved_model_id"] == "claude-opus-5-5-low"
    assert hw_run.resolve_plan("sonnet-agy")["resolved_model_id"] == "claude-sonnet-5-5-high"
    with pytest.raises(hw_run.HwRunError, match="accepts no effort levels"):
        hw_run.resolve_plan("orch-neon-agy", None, "high")
    with pytest.raises(hw_run.HwRunError, match="accepts no effort levels"):
        hw_run.resolve_plan("orch-carbon-agy", None, "high")


@pytest.mark.parametrize("ref, reason", [
    ("family:nonexistent@pi", "семейство или программа"),
    ("family:terra@agy", "семейство или программа"),
    ("family:@pi", "формат"),
    ("family:terra@", "формат"),
    ("family:terra@pi@extra", "формат"),
    (" family:terra@pi", "формат"),      # пробел внутри кавычек не делает ссылку обычным ключом
    ("family:terra@pi ", "формат"),
    ("Family:terra@pi", "формат"),
])
@pytest.mark.parametrize("section", ["ladder", "target_shares"])
def test_scoring_family_reference_errors(source, tmp_path, section, ref, reason):
    block = {"ladder": {"code": [ref]}} if section == "ladder" else {"target_shares": {ref: 0.2}}
    path = tmp_path / "roster.yaml"
    path.write_text(yaml.safe_dump({"scoring": block}))
    with pytest.raises(hw_scores.ScoresError, match=rf"scoring\.{section}.*{reason}"):
        hw_scores.load_scoring(path)


def test_scoring_family_ladder_requires_a_roster_key(source, tmp_path):
    path = tmp_path / "roster.yaml"
    path.write_text("scoring: {ladder: {code: ['family:terra@pi']}}")
    with pytest.raises(hw_scores.ScoresError, match=r"scoring\.ladder.*нет в roster"):
        hw_scores.load_scoring(path)


def test_scoring_family_reference_requires_a_ladder_task_type(source, tmp_path):
    path = tmp_path / "roster.yaml"
    path.write_text("scoring: {ladder: {typo: ['family:terra@pi']}}")
    with pytest.raises(hw_scores.ScoresError, match=r"scoring\.ladder.*неизвестный тип"):
        hw_scores.load_scoring(path)


@pytest.mark.parametrize(("scoring", "field"), [
    ({"ladder": {"code": ["family:terra@pi"]}}, "ladder"),
    ({"target_shares": {"family:terra@pi": 0.2}}, "target_shares"),
    ({"fallback": {"code": ["terra-pi"]}}, "fallback"),
])
def test_scoring_family_requires_a_valid_default(source, tmp_path, monkeypatch, scoring, field):
    registry = yaml.safe_load((ROOT / "models.yaml").read_text())
    registry["families"]["terra"]["recipes"]["pi"]["default_model"] = "missing-model"
    models_path = tmp_path / "models.yaml"
    models_path.write_text(yaml.safe_dump(registry))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(models_path))
    path = tmp_path / "roster.yaml"
    path.write_text(yaml.safe_dump({"models": [{"id": "terra-pi", "hw_run": {"family": "terra", "cli": "pi"}}],
                                   "scoring": scoring}))
    with pytest.raises(hw_scores.ScoresError, match=rf"scoring\.{field}.*по умолчанию"):
        hw_scores.load_scoring(path)


def test_recipe_key_needs_a_models_mapping():
    # models списком ([ghost]) — не словарь рецепта: ключ не считается допустимым
    assert not hw_scores._known_recipe_key({"models": ["ghost"]}, "ghost")
    assert hw_scores._known_recipe_key({"models": {"ghost": {}}}, "ghost")


def test_scoring_family_target_must_not_overwrite_a_share(source, tmp_path):
    path = tmp_path / "roster.yaml"
    key = hw_run.resolve_plan("terra-pi")["model_key"]
    path.write_text(yaml.safe_dump({"scoring": {"target_shares": {"family:terra@pi": 0.2, key: 0.3}}}))
    with pytest.raises(hw_scores.ScoresError, match=r"scoring\.target_shares.*повтор"):
        hw_scores.load_scoring(path)


def test_scoring_latest_change_reaches_suggest_retry_fallback_and_stats(source, tmp_path, monkeypatch):
    import hw_limits
    import limits as live_limits

    path = tmp_path / "roster.yaml"
    original = (ROOT / "roster.yaml").read_bytes()
    path.write_bytes(original)
    monkeypatch.setenv("HW_RUN_ROSTER", str(path))
    monkeypatch.setattr(hw_limits, "active", lambda: {})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    older = hw_run.resolve_plan("terra-pi")["model_key"]
    before = hw_scores.load_scoring()

    registry = yaml.safe_load((ROOT / "models.yaml").read_text())
    newer = "synthetic-terra-next"
    registry["families"]["terra"]["latest"] = newer
    models_path = tmp_path / "models.yaml"
    models_path.write_text(yaml.safe_dump(registry))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(models_path))
    after = hw_scores.load_scoring()
    assert after["ladder"] == {
        kind: [newer if key == older else key for key in names] for kind, names in before["ladder"].items()
    }
    assert older in before["ladder"]["check"] and newer in after["ladder"]["check"]
    assert after["fallback"] == before["fallback"]
    assert after["target_shares"] == {
        newer if key == older else key: share for key, share in before["target_shares"].items()
    }
    assert path.read_bytes() == original

    records = [{"kind": "run", "model": older, "task_type": "check", "status": "ok", "ts": 1}]
    monkeypatch.setattr(hw_scores, "read_records", lambda: records)
    lines = []
    hw_scores.cmd_suggest("check", out=lines.append)
    assert len(lines) == 1 and f"модель={newer}" in lines[0] and "мало данных (n=0" in lines[0]
    stats = hw_scores.cmd_stats(as_json=True)
    assert len(stats["keys"]) == 1 and older in stats["keys"][0]["key"]
    shares = {row["model"]: row for row in stats["shares"]}
    assert shares[newer] == {"model": newer, "actual": 0.0, "target": before["target_shares"][older]}
    assert shares[older] == {"model": older, "actual": 1.0, "target": None}

    glm = hw_run.resolve_plan("glm-pi")
    retry = hw_run._premature_ladder_plan(glm, "large", "implementation")
    assert retry["model_key"] == newer and retry["substituted_from"]["model"] == glm["model_key"]

    grok = hw_run.resolve_plan("grok-cursor")
    hydrogen = hw_run.resolve_plan("hydrogen-agy")
    monkeypatch.setattr(hw_limits, "reason", lambda key, _: "limit" if key == hydrogen["quota_key"] else None)
    fallback = hw_run._fallback_plan(grok, "check", "review", "limit")
    assert (fallback["agent"], fallback["model_key"]) == ("terra-pi", newer)
    assert fallback["substituted_from"]["model"] == grok["model_key"]


def test_scoring_ladders_and_fallbacks_follow_the_method(source):
    warnings = []
    config = hw_scores.load_scoring(warn=warnings.append)
    assert warnings == []

    def key(family, cli):
        return hw_run.model_registry().family_block({"family": family, "cli": cli})["default_model"]

    glm_flash = key("glm-flash", "pi")
    deepseek = key("ds-flash-free", "opencode2")
    terra, sol = key("terra", "pi"), key("sol", "pi")
    grok = key("grok", "cursor-agent")
    argon = key("argon", "agy")
    assert config["ladder"] == {
        "code": [glm_flash, deepseek, key("composer", "cursor-agent"), key("auto", "cursor-agent"), terra, sol],
        "large": [key("glm", "pi"), terra, sol],
        "check": [terra, key("haiku", "cursor-agent"), grok],
        "review": [argon, grok, terra],
    }
    actual_fallback = {}
    for kind, names in config["fallback"].items():
        actual_fallback[kind] = [
            (agent, hw_run.resolve_plan(agent, model or None)["model_key"])
            for agent, _, model in (name.partition(":") for name in names)
        ]
    hydrogen = ("hydrogen-agy", key("hydrogen", "agy"))
    composer = ("composer-cursor", key("composer", "cursor-agent"))
    terra_pi, sol_pi = ("terra-pi", terra), ("sol-pi", sol)
    grok_cursor = ("grok-cursor", grok)
    # Owner 22.12.2026: hermes (paid OpenAI API under a monthly cap) is the first replacement of glm-pi
    hermes = ("hermes", key("luna", "hermes"))
    haiku_claude = ("haiku-claude", key("haiku", "claude"))
    sonnet_claude = ("sonnet-claude", key("sonnet", "claude"))
    assert actual_fallback == {
        # claude workers are the last resort (ADR 0004): always the last two of code/large
        "code": [hermes, hydrogen, composer, terra_pi, sol_pi, haiku_claude, sonnet_claude],
        "large": [hermes, ("orch-argon-agy", key("orch-argon", "agy")), terra_pi, sol_pi, composer, haiku_claude, sonnet_claude],
        "check": [hydrogen, grok_cursor, terra_pi],
        "review": [grok_cursor, sol_pi, terra_pi],
    }
    # Owner 14.11.2026: Gemini Flash is in no ladder, its 15% goes to Argon.
    assert config["target_shares"] == {glm_flash: 0.5, deepseek: 0.15, argon: 0.15, terra: 0.2}


def test_scoring_family_models_are_not_pinned(source):
    roster = yaml.safe_load((ROOT / "roster.yaml").read_text())
    scoring = roster["scoring"]
    registry = yaml.safe_load((ROOT / "models.yaml").read_text())
    family_keys = set()
    for family, spec in registry["families"].items():
        for cli in spec["recipes"]:
            for speed in [None, *spec.get("speeds", [])] if cli == "opencode2" else [None]:
                block = hw_run.model_registry().family_block({"family": family, "cli": cli, "speed": speed}, registry)
                for key, model in block["models"].items():
                    family_keys.update([key, model.get("id", key)])
                    if cli in ("agy", "cursor-agent"):
                        family_keys.update(model.get("efforts", {}).values())
    for names in scoring["ladder"].values():
        assert family_keys.isdisjoint(names)
    assert family_keys.isdisjoint(scoring["target_shares"])
    # строже: в лестницах и долях только ссылки family:<семейство>@<программа> — так ключ,
    # выпавший из рецептов после смены latest, тоже не пройдёт как обычная строка
    for names in [*scoring["ladder"].values(), list(scoring["target_shares"])]:
        for name in names:
            assert re.fullmatch(r"family:[a-z0-9-]+@[a-z0-9-]+", name), name
    family_agents = {
        entry["id"] for entry in hw_run.model_registry().expand_roster(roster)["models"]
        if "family" in entry.get("hw_run", {})
    }
    for names in scoring["fallback"].values():
        for name in names:
            agent, colon, key = name.partition(":")
            assert key not in family_keys
            assert not (agent in family_agents and colon), name


def test_agy_models_are_help_and_second_opinion_not_main_rungs(source):
    # Owner 13.11.2026: agy models are «на подмоге и для второго мнения».
    config = hw_scores.load_scoring()
    agy_defaults = {
        agent: hw_run.resolve_plan(agent)["model_key"]
        for agent in ("agy", "agy-argon", "hydrogen-agy", "orch-argon-agy")
    }
    for kind in ("code", "large", "check"):
        assert set(agy_defaults.values()).isdisjoint(config["ladder"][kind]), kind
    assert config["ladder"]["review"][0] == agy_defaults["agy-argon"]  # second opinion after mandatory Codex
    assert config["fallback"]["code"][:2] == ["hermes", "hydrogen-agy"]
    assert config["fallback"]["large"][:2] == ["hermes", "orch-argon-agy"]


@pytest.mark.parametrize("task_type,agent", [
    ("code", "glm-pi"), ("large", "glm-pi"), ("check", "terra-pi"), ("review", "agy-argon")])
def test_every_ladder_step_has_an_agent_of_the_right_role(source, monkeypatch, task_type, agent):
    import hw_limits
    import limits as live_limits
    # Roles only: live quotas and dated blocks of this machine must not change the answer.
    monkeypatch.setattr(hw_limits, "active", lambda: {})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    entries = hw_scores._expand_roster(yaml.safe_load((ROOT / "roster.yaml").read_text()))["models"]
    ladder = hw_scores.load_scoring(ROOT / "roster.yaml", warn=lambda _m: None)["ladder"][task_type]
    picked = [hw_scores.pick_agent_and_effort(entries, model, task_type)[0] for model in ladder]
    assert None not in picked
    aliases = yaml.safe_load((ROOT / "roster.yaml").read_text())["hw_run_aliases"]
    assert aliases.get(picked[0], picked[0]) == agent  # legacy ids resolve to the new name
