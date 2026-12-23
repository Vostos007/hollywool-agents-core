"""Roster-driven models and efforts, bypass-flag admission, cursor-agent, any-repo use,
and the school preamble (default ecc, #665). Fake CLIs on PATH, synthetic roster, no network."""

import hashlib
import json
import re
import sys
from pathlib import Path

import time

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
from test_hw_run import (  # noqa: E402, F401  (fixtures and helpers)
    OC_TEXT,
    READ_ONLY_RULES,
    agent_with,
    agents_json,
    env,
    export_json,
    fake,
    fake_cursor,
    fake_opencode2,
    plain_env,
    read,
)

REPO = Path(__file__).resolve().parents[3]


def _pi_ok(env, thinking="high", model="glm-5.3-flash"):
    # thinking по умолчанию high: без явного --effort исполнитель теперь идёт на high (#664)
    message = {"role": "assistant", "model": model, "content": [{"type": "text", "text": "ok"}]}
    if thinking:
        message["thinkingLevel"] = thinking
    line = json.dumps({"type": "message_end", "message": message})
    fake(env, "pi", f"echo '{line}'\necho '{{\"type\":\"agent_end\"}}'\n")


class TestPlan:
    def test_default_model_and_default_effort_come_from_the_roster(self, env):
        plan = hw_run.resolve_plan("grok")
        assert plan["resolved_model_id"] == "grok-4.7-high"
        assert plan["requested_effort"] == "high" and plan["effort_source"] == "default"
        assert plan["native_effort_token"] == "grok-4.7-high"

    def test_model_key_selects_another_model(self, env):
        plan = hw_run.resolve_plan("glm-pi", "glm-5.3")
        assert plan["resolved_model_id"] == "glm-5.3" and plan["requested_model"] == "glm-5.3"
        assert plan["native_effort_token"] == "high"  # that model's own default_effort

    def test_unknown_model_is_refused_by_the_registry_without_echoing_unsafe_values(self, env):
        with pytest.raises(hw_run.HwRunError) as info:
            hw_run.resolve_plan(agent_with("pi"), "sk-SECRET MODEL;x")
        assert "SECRET" not in str(info.value)

    def test_effort_of_another_model_is_not_borrowed(self, env):
        with pytest.raises(hw_run.HwRunError, match="not one of"):
            hw_run.resolve_plan("glm-pi", "glm-5.3", "low")  # glm-5.3 lists only high

    def test_cursor_model_with_levels_but_no_default_takes_the_highest_below_max(self, env, monkeypatch):
        # Возврат Codex #664: модель без high и без default_effort больше не остаётся без
        # уровня — берётся наибольший уровень ниже max из efforts; отказ «needs an effort»
        # остаётся, когда ни один ключ efforts не является известным уровнем (уровень входит
        # в id модели agy/cursor-agent).
        entry = {"id": "x", "hw_run": {"cli": "cursor-agent", "default_model": "m", "models": {
            "m": {"efforts": {"low": "m-low"}}}}}
        monkeypatch.setattr(hw_run, "roster_entry", lambda _: entry)
        hw_run.model_registry().add("m", ["cursor-agent"])
        hw_run.model_registry().add("m-low", ["cursor-agent"])
        assert hw_run.resolve_plan("x")["resolved_model_id"] == "m-low"
        assert hw_run.resolve_plan("x", None, "low")["resolved_model_id"] == "m-low"
        odd = {"id": "y", "hw_run": {"cli": "cursor-agent", "default_model": "m", "models": {
            "m": {"efforts": {"mega": "m-mega"}}}}}
        monkeypatch.setattr(hw_run, "roster_entry", lambda _: odd)
        hw_run.model_registry().add("m-mega", ["cursor-agent"])
        with pytest.raises(hw_run.HwRunError, match="needs an effort"):
            hw_run.resolve_plan("y")

    def test_ultra_is_a_known_level_but_still_must_be_listed(self, env):
        assert "ultra" in hw_run.EFFORT_LEVELS
        with pytest.raises(hw_run.HwRunError, match="not one of") as info:
            hw_run.resolve_plan("glm-pi", None, "ultra")
        assert "no automatic substitution" in str(info.value)

    def test_receipts_carry_model_and_effort_fields(self, env):
        _pi_ok(env, thinking="high", model="glm-5.3")
        result = hw_run.run_task("glm-pi", "hi", model="glm-5.3", timeout_s=10, start_timeout_s=5)
        request = read(Path(result["job_dir"]), "request.json")
        for body in (request, result):
            assert body["requested_model"] == "glm-5.3"
            assert body["resolved_model_id"] == "glm-5.3"
            assert body["native_effort_token"] == "high"
        assert request["requested_effort"] == "high" and result["requested_effort"] == "high"
        assert result["status"] == "ok" and result["effort_match"] is True

    def test_a_run_on_another_model_than_requested_is_not_ok(self, env):
        _pi_ok(env, thinking="high", model="mdl")  # glm-5.3 was requested
        result = hw_run.run_task("glm-pi", "hi", model="glm-5.3", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_mismatch"
        assert result["answer"] == "ok"

    def test_roster_default_effort_is_verified_like_an_explicit_one(self, env):
        _pi_ok(env, thinking="low", model="glm-5.3")  # glm-5.3 defaults to high
        result = hw_run.run_task("glm-pi", "hi", model="glm-5.3", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "effort_mismatch"

    def test_cli_model_option_reaches_the_argv(self, env, capsys):
        _pi_ok(env, thinking="high", model="glm-5.3")
        rc = hw_run.main(["task", "--agent", "glm-pi", "--model", "glm-5.3", "--timeout", "10", "hi"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0 and out["resolved_model_id"] == "glm-5.3"
        command = read(Path(out["job_dir"]), "command.json")["argv"]
        assert command[command.index("--model") + 1] == "glm-5.3"

    def test_cli_refuses_an_unknown_model_and_an_unlisted_effort_with_exit_two(self, env, capsys):
        assert hw_run.main(["task", "--agent", agent_with("pi"), "--model", "probe-model-x", "hi"]) == 2
        assert hw_run.main(["task", "--agent", agent_with("pi"), "--effort", "medium", "hi"]) == 2
        assert "refused" in capsys.readouterr().out


class TestCursor:
    def test_argv_is_stream_json_with_every_bypass_flag_in_the_given_folder(self, env, tmp_path):
        argv = hw_run.build_argv("grok", "hi", workspace=tmp_path)
        assert argv[:2] == ["cursor-agent", "-p"]
        assert ["--output-format", "stream-json"] == argv[argv.index("--output-format") :][:2]
        assert "--mode" not in argv
        assert {"--yolo", "--trust", "--approve-mcps"} <= set(argv)
        assert ["--sandbox", "disabled"] == argv[argv.index("--sandbox") :][:2]
        assert ["--workspace", str(tmp_path)] == argv[argv.index("--workspace") :][:2]

    def test_matching_display_name_is_accepted_and_recorded(self, env):
        fake_cursor(env, "Grok 4.7 256K High")
        result = hw_run.run_task("grok", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["effort_match"] is True
        assert result["runtime_proof"]["model_match"] is True
        assert result["runtime_proof"]["expected_model"].startswith("Grok 4.7")

    def test_another_level_reported_by_init_fails_the_job(self, env):
        fake_cursor(env, "Grok 4.7 256K Low")  # grok-4.7-high was requested
        result = hw_run.run_task("grok", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_mismatch"
        assert result["answer"] == "ok" and result["effort_match"] is False

    def test_model_missing_from_the_catalog_is_unverified_not_ok(self, env):
        fake_cursor(env, "Grok 4.7 256K High", models="Available models\n\nauto - Auto\n")
        result = hw_run.run_task("grok", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"

    def test_a_fixed_level_model_is_compared_too(self, env):
        fake_cursor(env, "Composer 2.5")
        # правка, не review: composer — только воркер, режим review его не запускает (решение 30.11)
        result = hw_run.run_task("cursor-composer", "hi", timeout_s=10, start_timeout_s=5,
                                 task_mode="implementation", workdir=env)
        assert result["status"] == "ok" and result["effort_match"] is None

    def test_display_names_are_equal_not_contained(self):
        key = hw_run._display_key
        assert key("Grok 4.7  Low​​") == key("Grok 4.7 256K Low")
        assert key("Composer 2.5 (current)") == key("Composer 2.5")
        # the catalog marks the default model it currently runs as both: `auto - Auto (current, default)`
        assert key("Auto (current, default)") == key("Auto") == key("Auto (default)")
        assert key("Auto (current, default) High") != key("Auto")
        assert key("Auto (beta)") != key("Auto")
        # medium has no level word: containment would also accept the High run for it
        assert key("Claude Opus 5.5 1M") != key("Claude Opus 5.5 1M High")
        assert key("Claude Opus 5.5 1M") == key("Claude Opus 5.5")

    def test_untrusted_workspace_is_named_with_the_owner_hint(self, env):
        fake(
            env,
            "cursor-agent",
            """
            echo "Do you trust the contents of this directory? Pass --trust, --yolo, or -f" >&2
            exit 1
        """,
        )
        # правка от ревьюера идёт с предупреждением, не отказом (круг 3: жёсткая роль только у проверки)
        result = hw_run.run_task("grok", "hi", timeout_s=10, start_timeout_s=5, task_mode="implementation",
                                 workdir=env)
        assert result["status"] == "failed" and result["reason"] == "workspace_untrusted"
        assert "interactively" in result["hint"] and str(env) in result["hint"]
        command = read(Path(result["job_dir"]), "command.json")["argv"]
        assert "--trust" in command and "--yolo" in command

    def test_parser_reads_model_from_init_not_from_the_answer(self):
        events = [
            {"type": "system", "subtype": "init", "model": "Real Model", "session_id": "s"},
            {"type": "result", "subtype": "success", "is_error": False, "result": "I am Fake Model",
             "session_id": "s"},
        ]
        parsed = hw_run._parse_cursor(events, "")
        assert parsed["reported_model"] == "Real Model" and parsed["complete"] is True




class TestUbModePreamble:
    """Школы hw-run (#665; ub — одна из них): каждая программа получает текст школы, затем строку
    приоритета правил проекта, затем задачу."""

    @pytest.mark.parametrize("school", ["ecc", "ub", "matt", "poteto"])
    def test_every_adapter_gets_the_school_text_then_the_priority_line_then_the_task(
            self, env, tmp_path, school):
        skill = hw_run._school_skill(school)[0].read_text(encoding="utf-8")
        for agent in ("glm-pi", "grok", "glm-5.3", "agy"):
            plan = hw_run.resolve_plan(agent)
            argv = hw_run.argv_for(plan, hw_run.load_skill_preamble(plan["cli"], school=school) + "THE-TASK",
                                   workspace=tmp_path)
            text = argv[-1]
            assert skill.strip() in text, agent
            assert "AGENTS.md/CLAUDE.md, если есть) старше этого скилла" in text
            assert "никаких прямых push в main" in text and text.endswith("THE-TASK")
            assert not text.startswith(("-", "@")), agent
            assert "--skill" not in argv, agent


    def test_pi_gets_the_school_text_not_a_skill_flag(self, env, tmp_path):
        # pi puts only the description and path of a --skill into its prompt, not the body.
        plan = hw_run.resolve_plan("glm-pi")
        argv = hw_run.argv_for(plan, hw_run.load_skill_preamble("pi") + "THE-TASK", workspace=tmp_path)
        assert "--skill" not in argv
        marker = "First Make it Work"
        assert marker in hw_run.UB_MODE_SKILL.read_text(encoding="utf-8")
        assert marker not in argv[-1]  # без школы ub текст ub-mode не едет (#665)
        assert hw_run.ECC_MODE_SKILL.read_text(encoding="utf-8").strip() in argv[-1]
        assert argv[-1].endswith("THE-TASK")
        argv = hw_run.argv_for(plan, hw_run.load_skill_preamble("pi", school="ub") + "THE-TASK",
                               workspace=tmp_path)
        assert marker in argv[-1] and argv[-1].endswith("THE-TASK") and "--skill" not in argv

    def test_request_keeps_the_old_effort_field_as_an_alias(self, env):
        _pi_ok(env, thinking="low")
        result = hw_run.run_task("glm-pi", "TASK-TEXT", effort="low", timeout_s=10, start_timeout_s=5)
        request = read(Path(result["job_dir"]), "request.json")
        assert request["effort"] == request["requested_effort"] == "low"

    def test_request_skill_delivery_matches_what_was_sent(self, env):
        _pi_ok(env)
        result = hw_run.run_task("glm-pi", "TASK-TEXT", timeout_s=10, start_timeout_s=5)
        assert read(Path(result["job_dir"]), "request.json")["skill_delivery"] == "prompt_preamble"

    def test_pi_prompt_that_reaches_the_process_contains_the_body(self, env, tmp_path):
        seen = tmp_path / "prompt.txt"
        fake(env, "pi", f'for a in "$@"; do last="$a"; done\nprintf "%s" "$last" > {seen}\n')
        hw_run.run_task("glm-pi", "TASK-TEXT", timeout_s=10, start_timeout_s=5)
        text = seen.read_text(encoding="utf-8")
        assert hw_run.skill_text().strip() in text and text.endswith("TASK-TEXT")


    def test_request_records_skill_and_the_task_as_given(self, env):
        _pi_ok(env)
        result = hw_run.run_task("glm-pi", "TASK-TEXT", timeout_s=10, start_timeout_s=5)
        request = read(Path(result["job_dir"]), "request.json")
        # ponytail едет в преамбуле каждого комплекта (решение 28.11)
        assert request["skills"] == [hw_run.ECC_MODE_SKILL_ID, hw_run.PONYTAIL_SKILL_ID]
        assert request["prompt"] == "TASK-TEXT"
        assert request["school"] == request["preset"] == "ecc"
        command = read(Path(result["job_dir"]), "command.json")["argv"]
        assert "see request.json" in command[-1]

    def test_implementation_mode_gets_it_too(self, env, tmp_path):
        _pi_ok(env)
        result = hw_run.run_task("glm-pi", "x", task_mode="implementation", workdir=tmp_path,
                                 timeout_s=10, start_timeout_s=5)
        assert read(Path(result["job_dir"]), "request.json")["skills"] \
            == [hw_run.ECC_MODE_SKILL_ID, hw_run.PONYTAIL_SKILL_ID]


    def test_a_changed_skill_file_warns_and_runs_with_the_current_text(self, env, monkeypatch, capsys):
        monkeypatch.setattr(hw_run, "UB_MODE_SKILL_SHA256", "0" * 64)
        _pi_ok(env)
        result = hw_run.run_task(agent_with("pi"), "hi", school="ub", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok"
        assert any("differs from the vendored copy" in w for w in result["warnings"])
        assert "differs from the vendored copy" in capsys.readouterr().err

    def test_a_missing_skill_file_warns_and_runs_without_the_school_text(
        self, env, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(hw_run, "UB_MODE_SKILL", tmp_path / "absent.md")
        seen = tmp_path / "prompt.txt"
        fake(env, "pi", f'for a in "$@"; do last="$a"; done\nprintf "%s" "$last" > {seen}\n')
        result = hw_run.run_task(agent_with("pi"), "TASK-TEXT", school="ub", timeout_s=10, start_timeout_s=5)
        assert any("without the skill preamble" in w for w in result["warnings"])
        # школа не доехала — преамбула из ponytail (решение 28.11) и гардрейлов (спека #659)
        ponytail = (f"ponytail skill, vendored as {hw_run.PONYTAIL_SKILL_ID}:\n\n"
                    f"{hw_run.PONYTAIL_SKILL.read_text(encoding='utf-8').strip()}\n\n")
        guardrails = (f"{hw_run.KIT_GUARDRAILS_ID.split('@')[0]}, vendored as {hw_run.KIT_GUARDRAILS_ID}:\n\n"
                      f"{hw_run.KIT_GUARDRAILS.read_text(encoding='utf-8').strip()}\n\n")
        runtime_block = hw_run._runtime_context_block(10, hw_run.STALL_TIMEOUT_S)
        assert seen.read_text(encoding="utf-8") == ponytail + guardrails + runtime_block + "---\n\n" + "TASK-TEXT"
        assert read(Path(result["job_dir"]), "request.json")["skills"] == [hw_run.PONYTAIL_SKILL_ID]

    def test_an_oversized_skill_file_is_never_inlined(self, env, monkeypatch, tmp_path):
        big = tmp_path / "big.md"
        big.write_bytes(b"x" * (hw_run.SCHOOL_SKILL_LIMIT + 1))
        monkeypatch.setattr(hw_run, "UB_MODE_SKILL", big)
        monkeypatch.setitem(hw_run.KIT_SKILL_FILES, "ponytail",
                            (big, hw_run.PONYTAIL_SKILL_ID, "0" * 64, big))  # ponytail — под тем же правилом размера
        monkeypatch.setitem(hw_run.KIT_PROMPT_PARTS, "guardrails",
                            (big, hw_run.KIT_GUARDRAILS_ID, "0" * 64))  # гардрейлы — под тем же правилом
        assert hw_run.load_skill_preamble("pi", school="ub") == ""  # the argv guard stays

    def test_the_final_string_not_the_task_is_size_limited(self, env):
        room = hw_run.MAX_FINAL_PROMPT_BYTES - len(hw_run.load_skill_preamble("cursor-agent").encode())
        with pytest.raises(hw_run.HwRunError, match="over"):
            hw_run.run_task("grok", "x" * (room + 1))
        assert hw_run.MAX_FINAL_PROMPT_BYTES < 131_072  # MAX_ARG_STRLEN
        assert hw_run.list_jobs() == []

    def test_skill_text_keeps_a_pi_task_from_being_read_as_a_file(self, env):
        argv = hw_run.build_argv("glm-pi", hw_run.load_skill_preamble("pi") + "@/etc/os-release")
        assert not argv[-1].startswith(("@", "-"))


BYPASS_BY_CLI = {
    "pi": {"--approve"},
    "cursor-agent": {"--yolo", "--trust", "--approve-mcps"},
    "opencode2": {"--auto"},
    "agy": {"--dangerously-skip-permissions"},
}


class TestAnyRepository:
    """hw-run is global: a bare git repo that has none of our files must work for every adapter."""

    @pytest.fixture
    def foreign_repo(self, tmp_path):
        import subprocess

        repo = tmp_path / "some-other-project"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "main.txt").write_text("x")
        return repo

    @pytest.mark.parametrize("mode", ["review", "implementation"])
    @pytest.mark.parametrize("agent", ["glm-pi", "grok", "glm-5.3", "agy"])
    def test_argv_is_built_for_every_adapter_in_a_foreign_repo(
        self, env, foreign_repo, agent, mode
    ):
        plan = hw_run.resolve_plan(agent)
        prompt = hw_run.load_skill_preamble(plan["cli"]) + "TASK"
        argv = hw_run.argv_for(plan, prompt, 60, workspace=foreign_repo)
        assert BYPASS_BY_CLI[plan["cli"]] <= set(argv)  # review keeps them too: bwrap limits it
        assert argv[-1].endswith("TASK")
        if plan["cli"] == "cursor-agent":
            assert argv[argv.index("--workspace") + 1] == str(foreign_repo)


    @pytest.mark.parametrize("mode", ["review", "implementation"])
    def test_a_task_with_workdir_runs_in_that_repo_and_records_the_bypass_contract(
        self, env, foreign_repo, mode
    ):
        _pi_ok(env)
        result = hw_run.run_task("glm-pi", "look", task_mode=mode, workdir=foreign_repo,
                                 timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["workdir"] == str(foreign_repo)
        request = read(Path(result["job_dir"]), "request.json")
        assert request["task_mode"] == mode
        assert request["execution_contract"] == (
            "full_access_bypass_flags" if mode == "implementation" else "bwrap_read_only")
        command = read(Path(result["job_dir"]), "command.json")["argv"]
        assert "--skill" not in command
        assert ("--approve" in command) and request["confinement"] == request["execution_contract"]

    def test_cursor_trust_hint_names_the_folder_it_ran_in(self, foreign_repo):
        assert str(foreign_repo) in hw_run.cursor_trust_hint(foreign_repo)

    def test_no_project_names_or_paths_in_the_launcher_or_the_preamble(self, env):
        source = Path(hw_run.__file__).read_text(encoding="utf-8")
        text = source + "".join(hw_run.load_skill_preamble("agy", school=school) for school in hw_run.SCHOOLS)
        text += "".join(hw_run._school_skill(school)[0].read_text(encoding="utf-8") for school in hw_run.SCHOOLS)
        for word in ("shopware", "hollywool", "/Dev/", "run_worker_model"):
            assert word not in text.lower(), word
        roster = yaml.safe_load((REPO / "roster.yaml").read_text(encoding="utf-8"))
        blocks = json.dumps([a.get("hw_run") for a in roster["models"] if a.get("hw_run")])
        assert "shopware" not in blocks.lower() and "/Dev/" not in blocks


class TestLiveRoster:
    """The repository's roster.yaml: every hw_run block resolves and no model name is in the code."""

    @staticmethod
    def blocks():
        data = yaml.safe_load((REPO / "roster.yaml").read_text(encoding="utf-8"))
        return [{**m, "hw_run": hw_run.model_registry().family_block(m["hw_run"])}
                for m in data["models"] if "hw_run" in m]

    def test_every_model_and_level_resolves(self, monkeypatch):
        monkeypatch.setenv("HW_RUN_ROSTER", str(REPO / "roster.yaml"))
        count = 0
        registry = yaml.safe_load((REPO / "models.yaml").read_text(encoding="utf-8"))["models"]
        for entry in self.blocks():
            block = entry["hw_run"]
            assert block["cli"] in hw_run.HW_RUN_CLIS and block["default_model"] in block["models"]
            for key, spec in block["models"].items():
                efforts = spec.get("efforts")
                assert isinstance(efforts, dict), (entry["id"], key)
                assert set(efforts) <= set(hw_run.EFFORT_LEVELS), (entry["id"], key)
                if spec.get("default_effort"):
                    assert spec["default_effort"] in efforts, (entry["id"], key)
                for level in efforts or [None]:
                    model = registry.get(spec.get("id", key), {})
                    paid = model.get("cost") == "paid" or block["cli"] in model.get("paid_runtimes", [])
                    if paid and not hw_run.paid_route_allowed(block):  # the one paid route: hermes (#1124)
                        with pytest.raises(hw_run.HwRunError, match="платн"):
                            hw_run.resolve_plan(entry["id"], key, level, fast_ok=True)
                    else:
                        plan = hw_run.resolve_plan(entry["id"], key, level, fast_ok=True)
                        assert plan["resolved_model_id"], (entry["id"], key, level)
                        count += 1
        assert count > 40

    def test_pi_efforts_are_identity_tokens(self):
        for entry in self.blocks():
            if entry["hw_run"]["cli"] != "pi":
                continue
            for key, spec in entry["hw_run"]["models"].items():
                assert all(level == token for level, token in spec["efforts"].items()), (entry["id"], key)

    def test_cursor_reserve_agents_exist_without_panel_launch(self):
        text = (REPO / "roster.yaml").read_text(encoding="utf-8")
        # the open repository's copy (tools/hw-run/public_examples.py) carries no notes
        private = not text.startswith("# Generated by tools/hw-run/public_examples.py")
        materialized = hw_run.model_registry().expand_roster(yaml.safe_load(text))
        data = {m["id"]: m for m in materialized["models"]}
        for agent in ("cursor-opus", "cursor-sonnet", "cursor-haiku"):
            assert "launch" not in data[agent]
            if private:
                assert "малая квота cursor" in data[agent]["note"]
        haiku = data["cursor-haiku"]["hw_run"]["models"]
        assert haiku["haiku-5.5-nothink"]["efforts"]["low"] == "claude-haiku-5-5-low"
        assert haiku["haiku-5.5-thinking"]["efforts"]["low"] == "claude-haiku-5-5-thinking-low"
        assert "codex-spark" not in data

    def test_hw_run_code_holds_no_model_names(self):
        code = (REPO / "tools/hw-run/hw_run.py").read_text(encoding="utf-8")
        names = re.compile(r"gpt-\d|glm-\d|grok-\d|claude-(?:opus|sonnet|haiku)|gemini-\d|deepseek-|composer-\d")
        assert names.findall(code) == []
        for gone in ("PI_VERIFIED_EFFORTS", "NOTE_MODEL_RE", "EFFORT_SUFFIX", "HASH_VARIANT_EFFORT"):
            assert gone not in code



def _pick(parsed: dict):
    """Ответ ревью, который выберет hw-run (проверка идёт только в режиме review)."""
    return hw_run.hw_verdict.review_last_message(parsed["last_message_answer"], parsed["earlier_messages"])


def _oc_text(message: str, text: str) -> dict:
    return {"type": "text", "sessionID": "ses_x", "part": {"type": "text", "messageID": message, "text": text}}


SHA40 = "a" * 40
ACC = f"ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA40}"
NOTES = f"ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: {SHA40}\n1. `a.py:1` · **заметка** · x"
NOTES2 = f"ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: {SHA40}\n1. `a.py:1` · **заметка** · x, переписано"
RET = f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {SHA40}\n1. `a.py:1` · **блокирующая** · x"


def _parse(*messages):
    return hw_run.PARSERS["opencode2"]([_oc_text(m, t) for m, t in messages], "")


def test_opencode2_keeps_all_text_and_marks_the_last_message():
    """Отчёт может занимать несколько сообщений: answer хранит всё; последнее — отдельно."""
    parsed = _parse(("m1", NOTES), ("m2", NOTES2))
    assert parsed["answer"] == NOTES + NOTES2
    assert parsed["last_message_answer"] == NOTES2 and parsed["earlier_messages"] == [NOTES]
    assert parsed["complete"] is True


def test_opencode2_text_without_message_id_keeps_joining():
    events = [{"type": "text", "part": {"text": "a"}}, {"type": "text", "part": {"text": "b"}}]
    parsed = hw_run.PARSERS["opencode2"](events, "")
    assert parsed["answer"] == parsed["last_message_answer"] == "ab"


@pytest.mark.parametrize("earlier,final", [
    (NOTES, NOTES2),   # job-761fdf: два полных ответа, во втором переписана заметка
    (ACC, ACC), (RET, RET), (" " + ACC + "\n", ACC),
])
def test_opencode2_answer_written_twice_keeps_the_last(earlier, final):
    assert _pick(_parse(("m1", earlier), ("m2", final))) == final


@pytest.mark.parametrize("earlier", [
    RET,                                                         # ранний ВОЗВРАТ
    f"**Вердикт:** ВОЗВРАТ\nSHA: {SHA40}\n1. `a.py:1` · **blocking** · x",
    f"ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA40}\n1. `a.py:1` · **блокирующая** · x",
    f"ВЕРДИКТ: ПРИНЯТО\nSHA: {'b' * 40}",                       # другой SHA
    "Читаю дифф и тесты.",                                       # рабочая заметка
    "1. `a.py:1` · при повторе теряются данные",                 # пункт без пометки
    '{"verdict": "return", "sha": "' + SHA40 + '", "reasons": [], "findings": []}',
    "[" * 10000 + "]" * 10000,                                   # глубокий JSON
    "ing\n",                                                    # обрывок на стыке
])
def test_opencode2_anything_but_a_full_same_answer_keeps_the_glued_answer(earlier):
    """Ревью #800: отбрасывается только полный ответ с тем же словом и SHA."""
    assert _pick(_parse(("m1", earlier), ("m2", ACC))) is None


def test_opencode2_interleaved_message_is_a_fragment_and_keeps_the_glued_answer():
    parsed = _parse(("m1", "Проверил.\n1"), ("m2", "\n"), ("m1", ". `a.py:1` · теряются данные\n"), ("m3", ACC))
    assert _pick(parsed) is None


def test_opencode2_blank_parts_do_not_displace_the_answer():
    parsed = _parse(("m1", ACC), ("m2", ACC), ("m3", ""), ("m4", "\n"))
    assert _pick(parsed).strip() == ACC


def test_opencode2_part_without_id_stays_with_the_current_message():
    events = [_oc_text("msg_1", f"ВЕРДИКТ: ПРИНЯТО\n"), {"type": "text", "part": {"text": f"SHA: {SHA40}"}},
              _oc_text("msg_1", "\n1. `a.py:1` · **заметка** · x")]
    parsed = hw_run.PARSERS["opencode2"](events, "")
    assert parsed["last_message_answer"] == f"ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA40}\n1. `a.py:1` · **заметка** · x"


def test_opencode2_oversized_answer_is_not_picked():
    big = NOTES + " " + "x" * (hw_run.hw_verdict.REVIEW_PICK_LIMIT)
    assert _pick(_parse(("m1", big), ("m2", big))) is None


@pytest.mark.parametrize("earlier,final", [
    (f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {SHA40}\nсвободная проза без пункта", RET),          # не по грамматике
    (f"ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA40}\n1. `a.py:1` · **блокирующая** · x", RET),   # итог ≠ слову
])
def test_opencode2_dropped_answer_must_pass_the_whole_grammar_with_its_own_word(earlier, final):
    """Ревью #800, раунд 14: сравнивается слово заголовка, и весь текст — по грамматике."""
    assert _pick(_parse(("m1", earlier), ("m2", final))) is None


def test_opencode2_full_answers_interleaved_by_id_keep_the_glued_answer():
    """Ревью #800, раунд 14: A → B → A, каждый фрагмент — полный ответ: выбора нет."""
    assert _pick(_parse(("A", ACC), ("B", ACC), ("A", ACC))) is None


def test_opencode2_interleaving_returns_the_whole_text():
    """Ревью #800 на prev-rev: при перемежении в ранних — весь текст, включая хвост после повтора."""
    events = [_oc_text("A", "раз "), _oc_text("B", "два "), _oc_text("A", "три "), _oc_text("C", "четыре")]
    assert hw_run.hw_verdict.opencode_messages(events) == ("", ["раз два три четыре"])


def test_opencode2_limit_counts_utf8_bytes():
    note = "ж" * ((hw_run.hw_verdict.REVIEW_PICK_LIMIT // 4) + 10)  # символов меньше предела, байтов больше
    answer = f"ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: {SHA40}\n1. `a.py:1` · **заметка** · {note}"
    assert len(answer) * 2 < hw_run.hw_verdict.REVIEW_PICK_LIMIT < len(answer.encode()) * 2
    assert _pick(_parse(("m1", answer), ("m2", answer))) is None


@pytest.mark.parametrize("message_id", [[], {}, 5])
def test_opencode2_non_string_message_id_is_a_part_without_id(message_id):
    """Ревью #800, раунд 15: messageID не строка — как часть без id, без падения."""
    events = [{"type": "text", "sessionID": "s", "part": {"messageID": message_id, "text": ACC}}]
    parsed = hw_run.PARSERS["opencode2"](events, "")
    assert parsed["answer"] == ACC and _pick(parsed) == ACC


@pytest.mark.parametrize("first,second", [(NOTES + "\ud800", NOTES), (NOTES, NOTES + "\ud800")])
def test_opencode2_lone_surrogate_in_any_answer_means_no_pick(first, second):
    """Ревью #800, раунд 17: суррогат в любом участнике выбора — выбора нет (как на main)."""
    assert _pick(_parse(("m1", first), ("m2", second))) is None
