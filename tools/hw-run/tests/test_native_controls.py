"""Offline contract only: no CLI launch, provider request or installed changes."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("hw_run_proposal", ROOT / "hw_run.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

pytestmark = pytest.mark.usefixtures("permissive_registry")


def _entry(cli, model="synthetic", efforts=None, default=None, provider=None):
    spec = {"efforts": efforts or {}}
    if default:
        spec["default_effort"] = default
    block = {"cli": cli, "default_model": model, "models": {model: spec}}
    if provider:
        block["provider"] = provider
    return {"id": "synthetic", "hw_run": block}


RECIPES = {
    "pi": _entry("pi", provider="synthetic"),
    "opencode2": _entry("opencode2", "synthetic/model"),
    "agy": _entry("agy", "synthetic-high"),
    "cursor-agent": _entry("cursor-agent", "synthetic-high"),
}


BYPASS = {
    "pi": {"--approve"},
    "opencode2": {"--auto"},
    "agy": {"--dangerously-skip-permissions"},
    "cursor-agent": {"--yolo", "--trust", "--approve-mcps"},
}
# Never in any mode. The one exception is --standalone (owner 30.11): opencode2 gets it in review,
# where the shared background service outside the sandbox must not be reached; never in implementation.
NEVER = {"--no-approve", "--pure", "--agent"}
REVIEW_ONLY = {"--standalone"}
# Флаги сужения контекста — только с явно выбранным узким комплектом (task --kit, ADR 0001:
# ради экономии, не ради безопасности) и с записью kit в квитанции; без --kit — по-прежнему
# никогда (решение владельца 19.11 «инструменты не урезать» в силе для урезания ради защиты).
NARROW = {"--no-mcp", "--no-skills", "--no-context-files"}
# pi only: discovered extensions (the lane guard pi_jev.ts blocks bash) are off under hw-run, and
# pi's own built-in MCP/codemode extensions are loaded back explicitly. Any other -e is refused.
PI_EXTENSION_FLAGS = {"--no-extensions", "-e"}


def test_every_program_is_launched_with_its_bypass_flags_and_no_confinement(monkeypatch):
    for name, entry in RECIPES.items():
        monkeypatch.setattr(runner, "roster_entry", lambda _, x=entry: x)
        argv = runner.build_argv("synthetic", "synthetic")
        assert BYPASS[name] <= set(argv), name
        assert not NEVER.intersection(argv), name
        assert not REVIEW_ONLY.intersection(argv), name  # the implementation argv joins the shared service
        assert not NARROW.intersection(argv), name  # без --kit сужения нет
        if name == "pi":
            assert "--no-extensions" in argv
            assert [argv[i + 1] for i, a in enumerate(argv) if a == "-e"] == [
                "builtin:mcp", "builtin:codemode", "builtin:tool-search"]
        else:
            assert not PI_EXTENSION_FLAGS.intersection(argv), name
        assert "--sandbox" not in argv or argv[argv.index("--sandbox") + 1] == "disabled", name


def test_narrowing_flags_only_with_an_explicit_kit_and_the_kit_in_the_receipt(monkeypatch):
    """--no-mcp/--no-skills разрешены только при явно выбранном узком комплекте; квитанция
    несёт kit; обход подтверждений остаётся на месте (ADR 0001, #666)."""
    monkeypatch.setattr(runner, "roster_entry", lambda _, x=RECIPES["pi"]: x)
    argv = runner.build_argv("synthetic", "synthetic", kit="bare")
    assert NARROW <= set(argv)
    assert not NEVER.intersection(argv)
    assert BYPASS["pi"] <= set(argv)  # флаги обхода подтверждений при любом комплекте
    assert "--no-approve" not in argv
    plan = runner.plan_launch(runner.resolve_plan("synthetic"), "t", school="ecc",
                              task_mode="review", task_type="review", workdir=Path.cwd(), kit="bare")
    assert plan["journal"]["kit"] == "bare"


def test_child_configuration_does_not_disable_native_policy_sources():
    forbidden = {"OPENCODE_DISABLE_CLAUDE_CODE", "OPENCODE_DISABLE_PROJECT_CONFIG",
                 "OPENCODE_DISABLE_EXTERNAL_SKILLS", "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS",
                 "OPENCODE_CONFIG_PROJECT_DISABLE"}
    for values in runner.ADAPTER_ENV.values():
        assert not forbidden.intersection(values)

def test_codex_and_claude_follow_the_roster_role(monkeypatch, tmp_path):
    """ADR 0004: запрет программы снят; маршрут codex/claude идёт с ролью записи roster
    (implementation требует worker, review — reviewer), отказ — до папки задания и процесса."""
    import pytest
    _forbid_effects(monkeypatch)
    for cli in ("codex", "claude"):
        for can, kwargs, role in ((["reviewer"], {"write": True}, "worker"), (["worker"], {}, "reviewer")):
            entry = {**_entry(cli), "can": can}
            monkeypatch.setattr(runner, "roster_entry", lambda _, x=entry: x)
            with pytest.raises(runner.HwRunError, match=f"роль {role}"):
                runner.run_task("synthetic", "prompt", workdir=tmp_path, **kwargs)
        entry = {**_entry(cli), "can": ["worker", "reviewer"]}
        monkeypatch.setattr(runner, "roster_entry", lambda _, x=entry: x)
        assert runner.build_argv("synthetic", "synthetic")[0] == cli


def _forbid_effects(monkeypatch):
    import pytest
    monkeypatch.setattr(runner, "jobs_root", lambda: pytest.fail("created job before refusal"))
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: pytest.fail("provider started"))


def test_an_unknown_program_is_refused_by_the_plan_before_any_job_or_process(monkeypatch, tmp_path):
    import pytest
    _forbid_effects(monkeypatch)
    for cli in ("future-adapter",):  # codex and claude are known programs now: test_codex_and_claude_follow_the_roster_role
        entry = _entry(cli)
        monkeypatch.setattr(runner, "roster_entry", lambda _, x=entry: x)
        for write in (False, True):
            with pytest.raises(runner.HwRunError):
                runner.run_task("synthetic", "prompt", workdir=tmp_path, write=write)


def test_wrapper_does_not_replace_inherited_permission_config(monkeypatch):
    monkeypatch.setenv("OPENCODE_PERMISSION", '{"read":"deny"}')
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"permission":{"read":"deny"}}')
    assert not any("OPENCODE_PERMISSION" in values or "OPENCODE_CONFIG_CONTENT" in values
                   for values in runner.ADAPTER_ENV.values())




def test_implementation_mode_requires_explicit_worktree_before_launch(monkeypatch):
    import pytest
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: pytest.fail("provider started"))
    with pytest.raises(runner.HwRunError, match="explicit --workdir"):
        runner.run_task("synthetic", "implement", task_mode="implementation")
    with pytest.raises(runner.HwRunError, match="conflicts"):
        runner.run_task("synthetic", "review", task_mode="review", write=True)
    with pytest.raises(runner.HwRunError, match="task mode"):
        runner.run_task("synthetic", "work", task_mode="invalid")


def test_unlisted_effort_refused_before_job_or_provider(monkeypatch, tmp_path):
    import pytest
    entry = _entry("pi", "glm-5.3-flash", {"low": "low", "high": "high", "max": "max"}, provider="zai-coding-cn")
    monkeypatch.setattr(runner, "roster_entry", lambda _: entry)
    _forbid_effects(monkeypatch)
    with pytest.raises(runner.HwRunError, match="not one of"):
        runner.run_task("glm-pi", "synthetic", effort="medium", workdir=tmp_path, task_mode="implementation")


def test_roster_levels_pass_and_nothing_is_assumed_for_other_models(monkeypatch):
    entry = _entry("pi", "glm-5.3-flash", {"low": "low", "high": "high", "max": "max"}, provider="zai-coding-cn")
    monkeypatch.setattr(runner, "roster_entry", lambda _: entry)
    for level in ("low", "high", "max"):
        assert runner.resolve_plan("glm-pi", None, level)["native_effort_token"] == level
    other = _entry("pi", "other-model", provider="zai-coding-cn")
    monkeypatch.setattr(runner, "roster_entry", lambda _: other)
    import pytest
    with pytest.raises(runner.HwRunError, match="accepts no effort"):
        runner.resolve_plan("glm-pi", None, "high")


def test_requested_observed_effort_contract_is_explicit():
    assert runner.effort_contract("medium", "medium", "high") == {
        "requested_effort": "medium", "native_effort_token": "medium",
        "observed_effort": "high", "effort_match": False}
    assert runner.effort_contract("low", "low", "low")["effort_match"] is True
    assert runner.effort_contract("high", "high", None)["effort_match"] is None
    assert runner.effort_contract("xhigh", "grok-4.7-xhigh", "grok-4.7-xhigh")["effort_match"] is True


def test_unsafe_existing_job_root_refused_without_chmod(monkeypatch, tmp_path):
    import pytest, os
    p=tmp_path/'jobs';p.mkdir(mode=0o755);p.chmod(0o755)
    with pytest.raises(PermissionError): runner.private_directory(p)
    assert p.stat().st_mode & 0o777 == 0o755
    link=tmp_path/'link';link.symlink_to(p,target_is_directory=True)
    with pytest.raises(PermissionError): runner.private_directory(link)


def test_json_and_lock_files_created_private_under_open_umask(tmp_path):
    import os
    old=os.umask(0)
    try:
        runner.write_json(tmp_path/'receipt.json', {'synthetic':True})
        with runner.job_lock(tmp_path): pass
    finally: os.umask(old)
    assert (tmp_path/'receipt.json').stat().st_mode & 0o777 == 0o600
    assert (tmp_path/'.lock').stat().st_mode & 0o777 == 0o600


# --- review task: confinement by the environment (bwrap), the program's argv is unchanged (owner 28.10) ---

BYPASS_FLAGS = {"--yolo", "--approve-mcps", "--auto", "--dangerously-skip-permissions", "--approve"}


def test_review_and_implementation_use_the_same_program_argv_with_bypass_flags(monkeypatch):
    # argv_for knows the task mode for ONE flag (owner 30.11): opencode2's --standalone in review.
    # Nothing else differs between the modes and nothing narrows a review.
    import inspect
    assert "write" not in inspect.signature(runner.argv_for).parameters
    for name in RECIPES:
        monkeypatch.setattr(runner, "roster_entry", lambda _, x=RECIPES[name]: x)
        modes = {mode: runner.plan_launch(runner.resolve_plan("synthetic"), "t", school="ecc", task_mode=mode,
                                          task_type="review", workdir=Path.cwd())["argv"]
                 for mode in ("review", "implementation")}
        review, implementation = modes["review"], modes["implementation"]
        assert BYPASS[name] <= set(review), name
        assert not NEVER.intersection(review), name
        assert not REVIEW_ONLY.intersection(implementation), name
        assert not {"--no-mcp", "--exclude-tools", "ask"}.intersection(review), name
        assert "--sandbox" not in review or review[review.index("--sandbox") + 1] == "disabled", name
        if name == "opencode2":
            assert review[:3] == ["opencode2", "run", "--standalone"]
            assert implementation[:3] == ["opencode2", "run", "--auto"] and review[3:-1] == implementation[2:-1]
        else:
            # флаги программ одни; у правки к заданию едет граница ответа (владелец 24.12.2026)
            assert review[:-1] == implementation[:-1] and "--standalone" not in review, name
        assert implementation[-1] == review[-1] + "\n\n" + runner.ANSWER_LIMIT_NOTE, name
    monkeypatch.setattr(runner, "roster_entry", lambda _, x=RECIPES["pi"]: x)
    pi = runner.build_argv("synthetic", "synthetic")
    assert pi[pi.index("--tools") + 1] == "read,grep,find,ls,bash,edit,write,codemode"


def test_a_caller_that_names_no_mode_gets_the_review_safe_opencode2_command(monkeypatch):
    """Owner 30.11: without a mode argv_for builds the review command (a private server); only an explicit
    implementation joins the shared background service. build_argv is the implementation command."""
    monkeypatch.setattr(runner, "roster_entry", lambda _, x=RECIPES["opencode2"]: x)
    plan = runner.resolve_plan("synthetic")
    assert runner.argv_for(plan, "t")[2] == "--standalone"
    assert "--standalone" not in runner.argv_for(plan, "t", task_mode="implementation")
    assert runner.build_argv("synthetic", "t")[2] == "--auto"


def test_review_confinement_is_one_named_environment_limit_and_implementation_is_full_access():
    assert runner.REVIEW_CONFINEMENT == "bwrap_read_only"
    assert runner.FULL_ACCESS == "full_access_bypass_flags"
    for gone in ("agy_review_guard", "pi_fence", "PI_REVIEW_TOOLS", "confinement_for"):
        assert not hasattr(runner, gone), gone
    assert not (ROOT / "pi_workdir_fence.ts").exists()


# --- #664: уровень по умолчанию high; max только явно, причина записывается -------------------

def test_default_level_is_high_where_the_model_lists_it(monkeypatch):
    # Умолчание #664: без --effort модель идёт на high, если он есть в её efforts,
    # во всех режимах — и в implementation тоже (прежние default_effort/implementation_default_effort
    # действуют только у моделей без high).
    entry = _entry("pi", "glm-5.3-flash", {"low": "low", "high": "high", "max": "max"}, default="max", provider="zai-coding-cn")
    monkeypatch.setattr(runner, "roster_entry", lambda _, x=entry: x)
    for mode in (None, "implementation", "review"):
        plan = runner.resolve_plan("synthetic", task_mode=mode)
        assert plan["requested_effort"] == "high", mode
        assert plan["effort_source"] == "default" and plan["native_effort_token"] == "high", mode


def test_without_high_the_previous_defaults_stay(monkeypatch):
    spec = {"efforts": {"low": "low", "medium": "medium"},
            "default_effort": "low", "implementation_default_effort": "medium"}
    entry = {"id": "synthetic", "hw_run": {"cli": "pi", "provider": "zai-coding-cn",
                                           "default_model": "m", "models": {"m": spec}}}
    monkeypatch.setattr(runner, "roster_entry", lambda _, x=entry: x)
    plan = runner.resolve_plan("synthetic")
    assert plan["requested_effort"] == "low" and plan["effort_source"] == "default"
    impl = runner.resolve_plan("synthetic", task_mode="implementation")
    assert impl["requested_effort"] == "medium" and impl["effort_source"] == "default"


def test_explicit_max_without_reason_warns_with_reason_is_recorded(monkeypatch):
    entry = _entry("pi", "glm-5.3-flash", {"low": "low", "high": "high", "max": "max"}, provider="zai-coding-cn")
    monkeypatch.setattr(runner, "roster_entry", lambda _, x=entry: x)
    bare = runner.resolve_plan("synthetic", None, "max")
    assert bare["requested_effort"] == "max" and bare["effort_source"] == "explicit"
    assert bare["effort_reason"] is None
    assert any("max без причины" in w for w in bare["warnings"])
    reasoned = runner.resolve_plan("synthetic", None, "max", effort_reason="жёсткая задача T-1")
    assert reasoned["warnings"] == [] and reasoned["effort_reason"] == "жёсткая задача T-1"
    assert reasoned["effort_source"] == "explicit"


def test_without_high_default_max_yields_the_highest_level_below_max(monkeypatch):
    # Возврат Codex #664: default_effort: max у модели без high автоматически не выбирается —
    # берётся наибольший уровень ниже max из её efforts.
    entry = _entry("pi", efforts={"low": "low", "max": "max"}, default="max", provider="zai-coding-cn")
    monkeypatch.setattr(runner, "roster_entry", lambda _, x=entry: x)
    plan = runner.resolve_plan("synthetic")
    assert plan["requested_effort"] == "low" and plan["effort_source"] == "default"
    assert plan["effort_reason"] is None and plan["native_effort_token"] == "low"


def test_without_high_and_without_defaults_the_highest_below_max_is_taken(monkeypatch):
    # Возврат Codex #664: у модели без high без default_effort умолчания больше не оставляют
    # флаг unset — берётся наибольший уровень ниже max из efforts.
    entry = _entry("pi", efforts={"low": "low", "medium": "medium", "max": "max"}, provider="zai-coding-cn")
    monkeypatch.setattr(runner, "roster_entry", lambda _, x=entry: x)
    plan = runner.resolve_plan("synthetic")
    assert plan["requested_effort"] == "medium" and plan["effort_source"] == "default"


def test_max_as_the_only_level_is_not_taken_without_an_explicit_request(monkeypatch):
    # #664: max без явного --effort не выбирается, даже если он у модели единственный.
    entry = _entry("pi", efforts={"max": "max"}, provider="zai-coding-cn")
    monkeypatch.setattr(runner, "roster_entry", lambda _, x=entry: x)
    plan = runner.resolve_plan("synthetic")
    assert plan["requested_effort"] is None and plan["effort_source"] is None
    assert plan["native_effort_token"] is None and plan["effort_reason"] is None
    agy = _entry("agy", efforts={"max": "synthetic-max"})
    monkeypatch.setattr(runner, "roster_entry", lambda _, x=agy: x)
    with pytest.raises(runner.HwRunError, match="needs an effort"):
        runner.resolve_plan("synthetic")
