"""hw-run takes models only from the canonical registry (models.yaml): unknown and disabled
models are refused before any process starts; `--add` makes a model usable without code edits."""

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
from test_hw_run import ROSTER, agent_with, env, fake, plain_env  # noqa: E402, F401

REPO = Path(__file__).resolve().parents[3]
REGISTRY_CLI = REPO / "orchestration" / "model_registry.py"


def registry_cli(*args):
    return subprocess.run([sys.executable, str(REGISTRY_CLI), *args], capture_output=True, text=True)


def test_unknown_model_is_refused_and_no_process_starts(env, monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: started.append(a))
    with pytest.raises(hw_run.HwRunError) as info:
        hw_run.run_task(agent_with("pi"), "hi", model="probe-model-x", workdir=tmp_path)
    assert "неизвестная модель probe-model-x" in str(info.value) and "--add probe-model-x" in str(info.value)
    assert started == [] and hw_run.list_jobs() == []


def test_cli_exit_two_for_an_unknown_model(env, capsys):
    assert hw_run.main(["task", "--agent", agent_with("pi"), "--model", "probe-model-x", "hi"]) == 2
    assert "неизвестная модель" in capsys.readouterr().out


def test_add_to_the_registry_makes_hw_run_accept_without_code_or_roster_edits(env):
    pi = agent_with("pi")
    with pytest.raises(hw_run.HwRunError):
        hw_run.resolve_plan(pi, "probe-model-x")
    done = registry_cli("--add", "probe-model-x", "--runtimes", "pi")
    assert done.returncode == 0, done.stderr
    plan = hw_run.resolve_plan(pi, "probe-model-x", "high")
    assert plan["resolved_model_id"] == "probe-model-x" and plan["cli"] == "pi"
    assert plan["native_effort_token"] == "high"
    argv = hw_run.argv_for(plan, "hi")
    assert argv[argv.index("--model") + 1] == "probe-model-x"
    assert argv[argv.index("--thinking") + 1] == "high"


def test_a_runtime_the_registry_does_not_declare_is_refused(env):
    registry_cli("--add", "probe-model-x", "--runtimes", "codex")
    with pytest.raises(hw_run.HwRunError, match="не заявлена для pi"):
        hw_run.resolve_plan(agent_with("pi"), "probe-model-x")


def test_disabled_model_is_refused_with_the_registry_reason(env):
    registry_cli("--add", "test-disabled-y", "--runtimes", "pi")
    assert registry_cli("--disable", "test-disabled-y", "--reason", "причина из реестра").returncode == 0
    with pytest.raises(hw_run.HwRunError) as info:
        hw_run.resolve_plan(agent_with("pi"), "test-disabled-y")
    assert "причина из реестра" in str(info.value) and "--enable test-disabled-y" in str(info.value)
    registry_cli("--enable", "test-disabled-y")
    assert hw_run.resolve_plan(agent_with("pi"), "test-disabled-y")["resolved_model_id"] == "test-disabled-y"


def test_a_disabled_default_model_is_refused_too(env):
    default = yaml.safe_load(ROSTER)["models"][0]["hw_run"]["default_model"]
    assert registry_cli("--disable", default, "--reason", "off").returncode == 0
    with pytest.raises(hw_run.HwRunError, match="выключена"):
        hw_run.resolve_plan(agent_with("pi"))


def test_unsafe_unknown_id_is_refused_without_echo(env):
    with pytest.raises(hw_run.HwRunError) as info:
        hw_run.resolve_plan(agent_with("pi"), "sk-SECRET;rm -rf")
    assert "SECRET" not in str(info.value)


def test_registry_model_with_an_unknown_effort_level_is_refused(env):
    registry_cli("--add", "probe-model-x", "--runtimes", "pi")
    with pytest.raises(hw_run.HwRunError, match="effort is not one of"):
        hw_run.resolve_plan(agent_with("pi"), "probe-model-x", "SYNTH_BAD")


def test_changed_or_missing_ub_mode_skill_warns_and_runs(env, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(hw_run, "UB_MODE_SKILL_SHA256", "0" * 64)
    warnings = []
    assert hw_run.load_skill_preamble("pi", warnings, school="ub") and any("differs" in w for w in warnings)
    monkeypatch.setattr(hw_run, "UB_MODE_SKILL", tmp_path / "absent.md")
    warnings = []
    # школа не доехала — преамбула из ponytail (решение 28.11) и гардрейлов full (спека #659)
    ponytail_only = (f"ponytail skill, vendored as {hw_run.PONYTAIL_SKILL_ID}:\n\n"
                     f"{hw_run.PONYTAIL_SKILL.read_text(encoding='utf-8').strip()}\n\n"
                     f"{hw_run.KIT_GUARDRAILS_ID.split('@')[0]}, vendored as {hw_run.KIT_GUARDRAILS_ID}:\n\n"
                     f"{hw_run.KIT_GUARDRAILS.read_text(encoding='utf-8').strip()}\n\n---\n\n")
    assert hw_run.load_skill_preamble("pi", warnings, school="ub") == ponytail_only
    assert any("without the skill preamble" in w for w in warnings)
    assert "hw-run warning" in capsys.readouterr().err
    monkeypatch.setitem(hw_run.KIT_SKILL_FILES, "ponytail",
                        (tmp_path / "absent-too.md", hw_run.PONYTAIL_SKILL_ID, "0" * 64, tmp_path / "absent-too.md"))
    monkeypatch.setitem(hw_run.KIT_PROMPT_PARTS, "guardrails",
                        (tmp_path / "absent-too.md", hw_run.KIT_GUARDRAILS_ID, "0" * 64))
    warnings = []
    assert hw_run.load_skill_preamble("pi", warnings, school="ub") == ""  # не доехало ничего
    assert any("unusable" in w for w in warnings)


def effort_tokens(cli):
    block = next(e["hw_run"] for e in yaml.safe_load(ROSTER)["models"]
                 if (e.get("hw_run") or {}).get("cli") == cli)
    spec = block["models"][block["default_model"]]
    return block["default_model"], spec["efforts"], spec["default_effort"]


def test_the_final_effort_variant_id_is_checked_not_only_the_base_id(env, monkeypatch, tmp_path):
    base, efforts, default = effort_tokens("agy")
    only_base = tmp_path / "only-base.yaml"
    only_base.write_text(f"models:\n  {base}:\n    runtimes: [agy]\n", encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(only_base))
    with pytest.raises(hw_run.HwRunError, match="неизвестная модель"):
        hw_run.resolve_plan(agent_with("agy"), None, default)  # the launched id is the variant


def test_a_disabled_effort_variant_is_refused_although_the_base_is_enabled(env):
    base, efforts, default = effort_tokens("agy")
    assert registry_cli("--disable", efforts[default], "--reason", "variant off").returncode == 0
    with pytest.raises(hw_run.HwRunError, match="variant off"):
        hw_run.resolve_plan(agent_with("agy"))
    other = next(level for level in efforts if level != default)
    assert hw_run.resolve_plan(agent_with("agy"), None, other)["resolved_model_id"] == efforts[other]


def test_openrouter_model_added_to_the_registry_is_still_refused(env):
    assert registry_cli("--add", "openrouter/probe-model-x", "--runtimes", "opencode2").returncode == 0
    with pytest.raises(hw_run.HwRunError, match="openrouter"):
        hw_run.resolve_plan(agent_with("opencode2"), "openrouter/probe-model-x")


def test_a_paid_registry_entry_is_refused_by_hw_run(env, tmp_path, monkeypatch):
    path = tmp_path / "paid.yaml"
    path.write_text("models:\n  probe-paid-z:\n    runtimes: [pi]\n    cost: paid\n", encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    with pytest.raises(hw_run.HwRunError, match="платн"):
        hw_run.resolve_plan(agent_with("pi"), "probe-paid-z")


def test_a_token_like_model_value_is_not_echoed_by_hw_run(env):
    with pytest.raises(hw_run.HwRunError) as info:
        hw_run.resolve_plan(agent_with("pi"), "sk-SYNTHETIC-SECRET")
    assert "SYNTHETIC-SECRET" not in str(info.value)
