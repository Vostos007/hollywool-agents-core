"""Offline protocol checks for the Wave B2 runtimes; no real CLIs are launched.

ADR 0004 (ticket 05): codex and claude are ordinary hw-run programs bounded by the roster role
and by the claude worker share; the program-level ban is gone."""
import json
import os
import re
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
import pytest  # noqa: E402
from test_hw_run import fake, read  # noqa: E402
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)
from test_hw_run_premature import git_repo  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
NOW = 1_800_000_000.0

ROUTES = {  # agent -> (program, role set, cost, family, model of the recipe)
    "sol-codex": ("codex", ["reviewer", "orchestrator", "worker"], "expensive", "sol", "gpt-6.2-sol"),
    "astra-codex": ("codex", ["reviewer", "orchestrator"], "expensive", "astra", "gpt-6.3-astra"),
    "terra-codex": ("codex", ["worker", "reviewer"], "mid", "terra", "gpt-6.1-terra"),
    "luna-codex": ("codex", ["worker"], "cheap", "luna", "gpt-6-luna"),
    "opus-claude": ("claude", ["reviewer", "orchestrator"], "expensive", "opus", "claude-opus-5-6"),
    "sonnet-claude": ("claude", ["worker", "reviewer"], "mid", "sonnet", "claude-sonnet-5-6"),
    "haiku-claude": ("claude", ["worker", "reviewer"], "cheap", "haiku", "claude-haiku-5-5"),
}


@pytest.fixture
def canon(monkeypatch):
    """The repository's own roster.yaml and models.yaml."""
    monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))
    monkeypatch.delenv("HW_RUN_MODELS_DISCOVERED", raising=False)


@pytest.mark.parametrize("agent,effort,runtime", [
    ("opus-claude", None, "claude-opus-5-5"),
    ("opus-cursor", "high", "claude-opus-5-5-high"),
    ("cursor-opus", "high", "claude-opus-5-5-high"),
])
def test_previous_opus_stays_selectable_by_name(canon, agent, effort, runtime):
    plan = hw_run.resolve_plan(agent, "claude-opus-5-5", effort, task_mode="review")
    assert plan["resolved_model_id"] == runtime
    assert not [w for w in plan.get("warnings") or [] if "effort" in w]
    assert hw_run.resolve_plan(agent, task_mode="review")["resolved_model_id"].startswith("claude-opus-5-6")


@pytest.mark.parametrize("agent,effort,runtime", [
    ("sonnet-claude", None, "claude-sonnet-5-5"),
    ("sonnet-cursor", "high", "claude-sonnet-5-5-high"),
    ("cursor-sonnet", "high", "claude-sonnet-5-5-high"),
])
def test_previous_sonnet_stays_selectable_by_name(canon, agent, effort, runtime):
    assert hw_run.resolve_plan(agent, "claude-sonnet-5-5", effort, task_mode="review")["resolved_model_id"] == runtime
    assert hw_run.resolve_plan(agent, task_mode="review")["resolved_model_id"].startswith("claude-sonnet-5-6")


# --- slice 1: registry data -------------------------------------------------------------------------


def test_codex_and_claude_are_ordinary_hw_run_programs():
    assert hw_run.HW_RUN_CLIS == ("pi", "cursor-agent", "opencode2", "agy", "codex", "claude", "hermes")
    assert not hasattr(hw_run, "OTHER_ROUTE_CLIS")


@pytest.mark.parametrize("agent", list(ROUTES))
def test_roster_entry_declares_role_cost_and_route(canon, agent):
    cli, can, cost, family, _model = ROUTES[agent]
    entry = hw_run.roster_entry(agent)
    assert entry["can"] == can and entry["cost"] == cost
    assert entry["hw_run"]["cli"] == cli and entry["hw_run"]["family"] == family
    assert entry["hw_run"]["provider"] == ("openai" if cli == "codex" else "anthropic")
    assert entry["hw_run"]["quota"] == cli


@pytest.mark.parametrize("agent", [a for a in ROUTES if a != "luna-codex"])
def test_every_recipe_model_is_declared_for_its_program_and_plans(canon, tmp_path, agent):
    cli, can, _cost, _family, model = ROUTES[agent]
    registry = hw_run.model_registry()
    declared = yaml.safe_load((ROOT / "models.yaml").read_text(encoding="utf-8"))["models"]
    block = registry.family_block(hw_run.roster_entry(agent)["hw_run"])
    for key, spec in block["models"].items():
        mid = spec.get("id", key)
        assert mid in declared and cli in declared[mid]["runtimes"], (agent, mid)
        registry.check(mid, cli)  # enabled, not paid, declared for the program
    plan = hw_run.resolve_plan(agent, task_mode="implementation" if "worker" in can else "review")
    assert (plan["cli"], plan["resolved_model_id"]) == (cli, model)
    argv = hw_run.argv_for(plan, "hi", workspace=tmp_path)
    assert argv[0] == cli and argv[argv.index("-m" if cli == "codex" else "--model") + 1] == model
    assert (not plan["efforts"]) if cli == "claude" else plan["efforts"].keys() >= {"low", "medium", "high"}


def test_codex_effort_rides_on_the_config_token_and_read_only_review(canon, tmp_path):
    plan = hw_run.resolve_plan("sol-codex", None, "medium", task_mode="implementation")
    argv = hw_run.argv_for(plan, "hi", workspace=tmp_path)
    assert argv[argv.index("-m") + 1] == "gpt-6.2-sol" and "-c" in argv
    assert argv[argv.index("-c") + 1] == "model_reasoning_effort=medium"
    assert "--dangerously-bypass-approvals-and-sandbox" in argv and "--json" in argv
    review = hw_run.argv_for(plan, "hi", workspace=tmp_path, task_mode="review")
    assert ["-s", "read-only"] == review[review.index("-s"):][:2]
    assert "--dangerously-bypass-approvals-and-sandbox" not in review


def test_claude_effort_flag_and_toolless_review(canon):
    plan = hw_run.resolve_plan("haiku-claude", task_mode="implementation")
    argv = hw_run.argv_for(plan, "hi")
    assert argv[argv.index("--model") + 1] == "claude-haiku-5-5"
    assert "--effort" not in argv
    assert "--dangerously-skip-permissions" in argv and "-p" in argv
    # every Claude mode keeps --no-session-persistence: no session files appear on the host
    # (round 3: it was lost for implementation mode on prev-rev..prev-rev)
    assert "--no-session-persistence" in argv
    review = hw_run.argv_for(plan, "hi", task_mode="review")
    assert "--permission-mode" in review and "plan" in review
    assert "Edit,Write,NotebookEdit,MultiEdit" in review and "--dangerously-skip-permissions" not in review
    assert "--no-session-persistence" in review


def test_luna_codex_is_registered_but_the_registry_keeps_luna_paid(canon):
    # gpt-6-luna is cost: paid in models.yaml since 29.10 (#455): every luna route, this one too.
    with pytest.raises(hw_run.HwRunError, match="платн"):
        hw_run.resolve_plan("luna-codex", task_mode="implementation")


def test_kits_table_admits_both_programs_to_full_and_refuses_bare_with_a_record():
    assert hw_run.kits_table()["full"]["programs"] == list(hw_run.HW_RUN_CLIS)
    for cli in ("codex", "claude"):
        with pytest.raises(hw_run.HwRunError) as err:
            hw_run.kit_entry(cli, "bare")
        assert f"недоступен для {cli}" in str(err.value) and "--help" in str(err.value)


def test_claude_workers_are_last_resort_only(canon):
    scoring = hw_scores.load_scoring()
    for kind in ("code", "large"):
        assert scoring["fallback"][kind][-2:] == ["haiku-claude", "sonnet-claude"], kind
    for names in scoring["ladder"].values():
        assert not {"haiku-claude", "sonnet-claude"} & set(names)


# --- slice 2: role boundaries replace the program ban -------------------------------------------------


def _forbid_effects(monkeypatch, tmp_path):
    """No process may start and no job folder may appear: the refusal precedes both."""
    jobs = tmp_path / "jobs"
    monkeypatch.setenv("HW_RUN_JOBS", str(jobs))
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("provider started"))
    return jobs


@pytest.mark.parametrize("agent,mode", [("opus-claude", "implementation"), ("astra-codex", "implementation"),
                                        ("luna-codex", "review")])
def test_role_boundaries_refuse_before_any_job_or_process(canon, monkeypatch, tmp_path, agent, mode):
    jobs = _forbid_effects(monkeypatch, tmp_path)
    with pytest.raises(hw_run.HwRunError, match="роль"):
        hw_run.run_task(agent, "hi", workdir=tmp_path, task_mode=mode)
    with pytest.raises(hw_run.HwRunError, match="роль"):
        hw_run.plan_task(agent, "hi", workdir=tmp_path, task_mode=mode)
    assert not jobs.exists() or not any(jobs.iterdir())


@pytest.mark.parametrize("agent,mode", [("opus-claude", "implementation"), ("astra-codex", "implementation"),
                                        ("luna-codex", "review")])
def test_cli_refuses_by_role_with_exit_2(canon, monkeypatch, tmp_path, capsys, agent, mode):
    jobs = _forbid_effects(monkeypatch, tmp_path)
    code = hw_run.main(["task", "--agent", agent, "--task-mode", mode, "--workdir", str(tmp_path), "hi"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["status"] == "refused" and "роль" in out["reason"] and agent in out["reason"]
    assert not jobs.exists() or not any(jobs.glob("job-*"))


@pytest.mark.parametrize("agent,mode", [("terra-codex", "implementation"), ("sol-codex", "implementation"),
                                        ("opus-claude", "review"), ("astra-codex", "review"),
                                        ("haiku-claude", "review")])
def test_route_with_the_role_plans(canon, tmp_path, agent, mode):
    assert hw_run.main(["task", "--agent", agent, "--task-mode", mode, "--workdir", str(tmp_path),
                        "--plan-only", "hi"]) == 0


def test_role_rule_is_for_the_two_lifted_programs_only(canon):
    # pi routes keep their behaviour: review without a declared review is open to a worker.
    hw_run.check_route_role("glm-pi", "review")
    hw_run.check_route_role("glm-pi", "implementation")
    with pytest.raises(hw_run.HwRunError, match="роль worker"):
        hw_run.check_route_role("opus-claude", "implementation")
    hw_run.check_route_role("opus-claude", "review")
    with pytest.raises(hw_run.HwRunError, match="роль reviewer"):
        hw_run.check_route_role("luna-codex", "review")


@pytest.mark.parametrize("agent", ["astra-codex", "opus-claude"])
def test_strong_models_work_only_on_render_and_only_by_name(canon, agent):
    """Владелец 22.12.2026: astra и opus — воркеры только для отрисовки (Blender, Figma, Canva)."""
    hw_run.check_route_role(agent, "implementation", "render")
    assert hw_run.resolve_plan(agent, task_mode="implementation", work_kind="render")["agent"] == agent
    for kind in (None, *(k for k in hw_run.hw_scores.WORK_KINDS if k != "render")):
        with pytest.raises(hw_run.HwRunError, match="роль worker"):
            hw_run.check_route_role(agent, "implementation", kind)
        with pytest.raises(hw_run.HwRunError, match="does not allow this worker route"):
            hw_run.resolve_plan(agent, task_mode="implementation", work_kind=kind)
    gap = hw_run.hw_scores.route_role_gap(hw_run.roster_entry(agent), "code", "implementation")
    assert gap is not None and gap[0] == "worker"  # подбор auto и suggest


@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-6-astra"])
def test_render_is_for_the_newest_model_only(canon, model):
    assert hw_run.resolve_plan("astra-codex", task_mode="implementation",
                               work_kind="render")["resolved_model_id"] == "gpt-6.3-astra"
    with pytest.raises(hw_run.HwRunError, match="does not allow this worker route"):
        hw_run.resolve_plan("astra-codex", model, task_mode="implementation", work_kind="render")


def test_render_goes_through_the_command(canon, tmp_path, capsys):
    run = ["task", "--task-mode", "implementation", "--workdir", str(tmp_path), "--plan-only", "--kind", "render"]
    assert hw_run.main([*run, "--agent", "astra-codex", "hi"]) == 0
    capsys.readouterr()
    assert hw_run.main([*run, "--agent", "opus-claude", "hi"]) == 2
    assert "claude_worker_reason_required" in capsys.readouterr().out


def test_sonnet_draws_on_the_newest_version(canon):
    """Владелец 23.12.2026: «добавь в художники модель sonnet latest»."""
    hw_run.check_route_role("sonnet-claude", "implementation", "render")
    plan = hw_run.resolve_plan("sonnet-claude", task_mode="implementation", work_kind="render")
    assert plan["resolved_model_id"] == "claude-sonnet-5-6"
    with pytest.raises(hw_run.HwRunError, match="claude-worker-reason"):
        hw_run.check_claude_worker(plan, "implementation", None)


@pytest.mark.parametrize("agent,mode,kind,role", [
    ("sol-codex", "review", "review", "reviewer"),
    ("haiku-claude", "implementation", "code", "worker"),
])
def test_native_selector_cannot_borrow_a_model_role(canon, tmp_path, monkeypatch, capsys, agent, mode, kind, role):
    path = tmp_path / "roster.yaml"
    roster = yaml.safe_load((ROOT / "roster.yaml").read_text(encoding="utf-8"))
    entry = next(e for e in roster["models"] if e["id"] == agent)
    restricted = {**entry, "id": "restricted-native", "can": [r for r in entry["can"] if r != role]}
    roster["models"].append(restricted)
    path.write_text(yaml.safe_dump(roster, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(path))

    plan = hw_run.resolve_plan(agent, task_mode=mode)
    model = plan["resolved_model_id"]
    assert role in hw_scores.model_roles(model)
    code = hw_run.main(["task", "--plan-only", "--agent", restricted["id"], "--task-mode", mode,
                        "--workdir", str(tmp_path), "hi"])
    assert code == 2 and role in json.loads(capsys.readouterr().out)["reason"]
    assert hw_run._substitute_allowed(agent, kind, mode, model=model)
    assert not hw_run._substitute_allowed(restricted["id"], kind, mode, model=model)


def test_a_recipe_without_hw_run_block_is_refused_as_before(canon):
    # the legacy panel entry `sol` (launch: codex --model …) has no hw-run recipe: no ban text
    with pytest.raises(hw_run.HwRunError, match="no hw_run block"):
        hw_run.resolve_plan("sol")


# --- slice 3: claude worker share (ADR 0004) ------------------------------------------------------------

DAY = 86400


def run_record(agent, ts, mode="implementation", **extra):
    return {"kind": "run", "agent": agent, "model": "m", "task_type": "code", "status": "ok",
            "ts": ts, "task_mode": mode, **extra}


def impl_records(total, claude, now=None):
    """total implementation runs inside the window, claude of them by a claude worker; the clock
    defaults to the real one (records go through the scores store in the launch tests)."""
    now = time.time() if now is None else now
    return [run_record("glm-pi", now - i * 3600) for i in range(total - claude)] + [
        run_record("haiku-claude", now - i * 3600) for i in range(claude)]


@pytest.mark.parametrize("total,claude,allowed,text", [
    (9, 1, True, "2/10 = 20.0%"), (10, 0, True, "1/11 = 9.1%"), (10, 1, False, "2/11 = 18.2%"),
    (19, 1, True, "2/20 = 10.0%"), (19, 2, False, "3/20 = 15.0%"),
])
def test_share_formula_is_prospective(canon, total, claude, allowed, text):
    records = impl_records(total, claude, now=NOW)
    share = hw_scores.claude_worker_share(records, now=NOW)
    assert (share["allowed"], share["claude_impl"], share["total_impl"]) == (allowed, claude, total)
    assert share["text"] == text and share["projected"] == text.split(" = ")[0]
    assert (share["refusal"] is None) is allowed
    if allowed:
        assert hw_scores.check_claude_worker_share(records, now=NOW) == share
    else:
        with pytest.raises(hw_scores.ScoresError, match=re.escape(text)):
            hw_scores.check_claude_worker_share(records, now=NOW)


def test_only_implementation_runs_of_the_window_count(canon):
    records = impl_records(10, 1, now=NOW) + [
        # 50 opus-claude review runs: neither numerator nor denominator
        *[run_record("opus-claude", NOW - i * 60, mode="review") for i in range(50)],
        # claude workers in review mode, verdicts, refusions without a mode, council answers
        run_record("haiku-claude", NOW - 60, mode="review"),
        {"kind": "verdict", "agent": "haiku-claude", "verdict": "accept", "ts": NOW},
        {"kind": "run", "agent": "haiku-claude", "task_type": "review", "status": "refused", "ts": NOW},
        {"kind": "council", "council_id": "c1", "ts": NOW},
        # older than the window, or in the future
        run_record("haiku-claude", NOW - 8 * DAY), run_record("glm-pi", NOW - 30 * DAY),
        run_record("haiku-claude", NOW + DAY),
    ]
    share = hw_scores.claude_worker_share(records, now=NOW)
    assert (share["claude_impl"], share["total_impl"]) == (1, 10)
    edge = hw_scores.claude_worker_share([run_record("haiku-claude", NOW - 7 * DAY)], now=NOW)
    assert edge["total_impl"] == 1  # the window edge itself counts


def test_scores_window_uses_start_time_not_completion_time(canon):
    records = impl_records(10, 0, now=NOW) + [
        run_record("haiku-claude", NOW, started_at=NOW - 8 * DAY),
    ]
    share = hw_scores.claude_worker_share(records, now=NOW)
    assert (share["claude_impl"], share["total_impl"], share["projected"]) == (0, 10, "1/11")


def test_an_agent_outside_the_roster_counts_in_the_denominator_only(canon):
    share = hw_scores.claude_worker_share([run_record("retired-agent", NOW), run_record("sonnet-cursor", NOW)], now=NOW)
    assert (share["claude_impl"], share["total_impl"]) == (0, 2)


@pytest.fixture
def fake_claude(canon, monkeypatch, tmp_path):
    """Real roster and registry, a fake claude on PATH that reports the model from its own argv,
    private jobs and HOME. The fake reports no effort: the real 2.1.332 result carries none."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    fake(bin_dir, "claude", r'''
        model=""
        while [ $# -gt 0 ]; do
          case "$1" in --model) model="$2"; shift;; esac
          shift
        done
        printf '{"type":"result","result":"done","session_id":"s1","is_error":false,"modelUsage":{"%s":{}}}\n' "$model"
    ''')
    return tmp_path


PROMPT_MARK = "PROMPT-MARK-7f3a"


def task_args(worktree, *extra):
    return ["task", "--agent", "haiku-claude", "--task-mode", "implementation",
            "--workdir", str(worktree), *extra, PROMPT_MARK]


@pytest.fixture
def worktree(tmp_path):
    folder = tmp_path / "wt"
    folder.mkdir()
    return folder


@pytest.fixture
def alias_claude(fake_claude, monkeypatch):
    roster = yaml.safe_load((ROOT / "roster.yaml").read_text())
    roster["hw_run_aliases"]["reserve-sonnet"] = "sonnet-claude"
    path = fake_claude / "roster.yaml"
    path.write_text(yaml.safe_dump(roster))
    monkeypatch.setenv("HW_RUN_ROSTER", str(path))
    return "reserve-sonnet"


def test_implementation_alias_cannot_select_opus(alias_claude, worktree, capsys):
    args = task_args(worktree, "--plan-only", "--model", "claude-opus-5-5", "--claude-worker-reason", "test")
    args[2] = alias_claude
    assert hw_run.main(args) == 2
    assert "family" in json.loads(capsys.readouterr().out)["reason"]


@pytest.mark.parametrize("agent,model", [("sonnet-claude", "claude-opus-5-5"), ("terra-codex", "gpt-6.2-astra")])
def test_worker_entry_cannot_borrow_a_reviewer_model(fake_claude, worktree, capsys, monkeypatch, agent, model):
    roster = yaml.safe_load((ROOT / "roster.yaml").read_text())
    route = next(entry["hw_run"] for entry in roster["models"] if entry["id"] == agent)
    route.pop("family")
    route.update(default_model=model, models={model: {}})
    path = fake_claude / "roster.yaml"
    path.write_text(yaml.safe_dump(roster))
    monkeypatch.setenv("HW_RUN_ROSTER", str(path))
    args = task_args(worktree, "--plan-only", "--claude-worker-reason", "test")
    args[2] = agent
    assert hw_run.main(args) == 2
    assert "model family does not allow this worker route" in json.loads(capsys.readouterr().out)["reason"]


def test_implementation_alias_records_canonical_agent_and_counts(alias_claude, worktree, capsys):
    for record in impl_records(10, 0):
        hw_scores.append_record(record)
    args = task_args(worktree, "--claude-worker-reason", "test")
    args[2] = alias_claude
    assert hw_run.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    (record,) = [record for record in hw_scores.read_records() if record.get("job_id") == result["job_id"]]
    assert record["agent"] == "sonnet-claude"
    assert hw_run.main([*args[:-1], "--plan-only", args[-1]]) == 2
    assert json.loads(capsys.readouterr().out)["projected"] == "2/12"
    historical = hw_scores.claude_worker_share([{**record, "agent": alias_claude}])
    assert historical["claude_impl"] == 1


def test_claude_worker_without_reason_is_refused_before_any_job(fake_claude, worktree, capsys):
    jobs = Path(os.environ["HW_RUN_JOBS"])
    assert hw_run.main(task_args(worktree)) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused" and out["reason"] == "claude_worker_reason_required"
    assert "--claude-worker-reason" in out["error"] and PROMPT_MARK not in json.dumps(out)
    assert not jobs.exists() or not any(jobs.glob("job-*"))
    assert hw_run.main(["task", "--plan-only", *task_args(worktree)[1:]]) == 2  # the plan refuses too


@pytest.mark.parametrize("reason", ["", "   ", "x" * 257, "bad\nreason"])
def test_claude_worker_reason_text_rule(fake_claude, worktree, capsys, reason):
    code = hw_run.main(task_args(worktree, "--claude-worker-reason", reason))
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "--claude-worker-reason" in out["error"]
    assert not reason.strip() or reason not in json.dumps(out)


def test_claude_worker_with_reason_under_cap_plans_and_launches(fake_claude, worktree, capsys):
    jobs = Path(os.environ["HW_RUN_JOBS"])
    reason = "GLM и terra на лимите, владелец разрешил haiku"
    assert hw_run.main(["task", "--plan-only", *task_args(worktree, "--claude-worker-reason", reason)[1:]]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["journal"]["claude_worker_reason"] == reason
    assert plan["argv"][plan["argv"].index("--model") + 1] == "claude-haiku-5-5"
    assert plan["claude_worker_share"]["projected"] == "1/1"  # the plan shows the prospective share
    hw_run.main(task_args(worktree, "--claude-worker-reason", reason))
    capsys.readouterr()
    (job,) = jobs.glob("job-*")
    request = read(job, "request.json")
    assert request["claude_worker_reason"] == reason and request["task_mode"] == "implementation"
    command = read(job, "command.json")["argv"]
    assert command[command.index("--model") + 1] == "claude-haiku-5-5" and "--dangerously-skip-permissions" in command
    result = read(job, "result.json")
    assert result["runtime_proof"]["model_match"] is True and result["runtime_proof"]["observed_model"] == "claude-haiku-5-5"
    assert result["status"] == "ok"
    (record,) = [r for r in hw_scores.read_records() if r.get("kind") == "run"]
    assert (record["agent"], record["task_mode"], record["status"]) == ("haiku-claude", "implementation", "ok")
    assert 0 < record["started_at"] == result["started_at"] == read(job, "status.json")["started_at"] <= record["ts"]


@pytest.mark.parametrize("agent", ["haiku-claude", "sonnet-claude", "opus-claude"])
def test_claude_result_verifies_model_without_effort(canon, tmp_path, agent):
    plan = hw_run.resolve_plan(agent)
    model = ROUTES[agent][4]
    output = json.dumps({"type": "result", "result": "done", "is_error": False, "modelUsage": {model: {}}})
    verdict = hw_run.classify("claude", 0, output, "", None)
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path)
    assert result["status"] == "ok" and proof["model_match"] is True
    assert plan["requested_effort"] is None


@pytest.mark.parametrize("agent", ["haiku-claude", "sonnet-claude", "opus-claude"])
def test_claude_explicit_effort_refused_before_process(canon, monkeypatch, tmp_path, agent):
    jobs = _forbid_effects(monkeypatch, tmp_path)
    with pytest.raises(hw_run.HwRunError, match="accepts no effort"):
        hw_run.resolve_plan(agent, effort="high")
    assert not jobs.exists()


def test_over_the_cap_a_reason_does_not_help_and_nothing_launches(fake_claude, worktree, capsys):
    # no job folder = no launch: the folder is created before the program starts (git reads are legit)
    jobs = Path(os.environ["HW_RUN_JOBS"])
    for record in impl_records(10, 1):
        hw_scores.append_record(record)
    assert hw_run.main(task_args(worktree, "--claude-worker-reason", "почему бы и нет")) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["reason"] == "claude_worker_share" and out["projected"] == "2/11" and out["share"] == pytest.approx(2 / 11, abs=1e-4)
    assert (out["claude_impl_7d"], out["total_impl_7d"], out["max_share"]) == (1, 10, 0.10)
    assert "2/11 = 18.2%" in out["error"]
    assert not jobs.exists() or not any(jobs.glob("job-*"))


def share_job(state, started_at, **status):
    jobs = Path(os.environ["HW_RUN_JOBS"])
    jobs.mkdir(mode=0o700, exist_ok=True)  # mkdir(parents=True) would use the ambient umask for this root
    job = jobs / "job-20260101T000000-000001"
    job.mkdir(mode=0o700)
    hw_run.write_json(job / "status.json", {"state": state, "started_at": started_at, **status})
    hw_run.write_json(job / "request.json", {"agent": "sonnet-claude", "task_mode": "implementation"})
    return job


@pytest.mark.parametrize("state", ["running", "done"])
def test_started_claude_job_counts_before_and_after_scores(fake_claude, worktree, capsys, state):
    started_at = time.time() - 10
    job = share_job(state, started_at)
    for record in impl_records(10, 0):
        hw_scores.append_record(record)
    args = task_args(worktree, "--claude-worker-reason", "test")

    def assert_share_refuses():
        assert hw_run.main(args) == 2
        out = json.loads(capsys.readouterr().out)
        assert (out["reason"], out["projected"]) == ("claude_worker_share", "2/12")
        assert (out["claude_impl_7d"], out["total_impl_7d"]) == (1, 11)
        assert list(job.parent.glob("job-*")) == [job]

    assert_share_refuses()
    hw_scores.append_record(run_record("sonnet-claude", time.time(), started_at=started_at, job_id=job.name))
    assert_share_refuses()


def test_claude_worker_refuses_nonprivate_jobs_root(fake_claude, worktree, capsys):
    jobs = Path(os.environ["HW_RUN_JOBS"])
    jobs.mkdir()
    jobs.chmod(0o755)  # make this denial independent of the test runner's umask
    assert hw_run.main(task_args(worktree, "--claude-worker-reason", "test")) == 1
    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["reason"], result["job_dir"]) == ("failed", "launch_error", None)
    assert result["stderr_tail"] == "PermissionError EACCES"
    assert jobs.stat().st_mode & 0o777 == 0o755 and not list(jobs.iterdir())


def test_old_running_claude_job_does_not_count(fake_claude, worktree, capsys):
    share_job("running", time.time() - 8 * DAY)
    for record in impl_records(10, 0):
        hw_scores.append_record(record)
    assert hw_run.main(task_args(worktree, "--plan-only", "--claude-worker-reason", "test")) == 0
    assert json.loads(capsys.readouterr().out)["claude_worker_share"]["projected"] == "1/11"


def test_plan_only_does_not_recover_an_orphan(fake_claude, worktree, capsys, monkeypatch):
    job = share_job("running", time.time() - 10, pid=99999999, runner_pid=99999999)
    before = (job / "status.json").read_bytes()
    monkeypatch.setattr(hw_run, "kill_group", lambda *a, **k: pytest.fail("plan tried to signal a process"))
    assert hw_run.main(task_args(worktree, "--plan-only", "--claude-worker-reason", "test")) == 0
    assert json.loads(capsys.readouterr().out)["claude_worker_share"]["projected"] == "2/2"
    assert (job / "status.json").read_bytes() == before
    assert not (job / "result.json").exists()


@pytest.mark.parametrize("total,expected", [(10, "2/12"), (19, "3/22")])
def test_same_account_retry_counts_as_a_second_launch(fake_claude, capsys, monkeypatch, total, expected):
    worktree = git_repo(fake_claude)
    for record in impl_records(total, 0):
        hw_scores.append_record(record)
    bin_dir = fake_claude / "bin"
    fake(bin_dir, "claude", r'''
        marker="$(dirname "$0")/attempts"
        answer="ОТКАЗ: не могу выполнить задачу"
        if [ -f "$marker" ]; then answer="Готово"; fi
        echo launch >> "$marker"
        printf '{"type":"result","result":"%s","is_error":false,"modelUsage":{"claude-haiku-5-5":{}}}\n' "$answer"
    ''')
    monkeypatch.setattr(hw_run, "_premature_ladder_plan", lambda *a, **k: None)
    args = task_args(worktree, "--claude-worker-reason", "test")
    hw_run.main(args)
    result = json.loads(capsys.readouterr().out)
    launches = (bin_dir / "attempts").read_text().splitlines()
    if total == 10:
        assert result["reason"] == "premature_finish" and launches == ["launch"]
        assert any("2/12" in note for note in result["notes"])
        assert "prior_starts" not in result
    else:
        assert result["status"] == "ok" and launches == ["launch", "launch"]
        (record,) = [row for row in hw_scores.read_records() if row.get("job_id") == result["job_id"]]
        first_start = result["attempts"][0]["started_at"]
        request = json.loads((Path(result["job_dir"]) / "request.json").read_text())
        assert request["prior_starts"] == [["haiku-claude", first_start]]
        assert record["prior_starts"] == [["haiku-claude", first_start]]
        assert 0 < first_start < record["started_at"] <= record["ts"]
    assert hw_run.main(task_args(worktree, "--plan-only", "--claude-worker-reason", "test")) == 2
    assert json.loads(capsys.readouterr().out)["projected"] == expected


def test_a_substitution_plan_needs_no_reason_but_meets_the_cap(fake_claude, worktree, monkeypatch):
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("provider started"))
    plan = hw_run.resolve_plan("haiku-claude", task_mode="implementation")
    with pytest.raises(hw_run.ClaudeWorkerRefused, match="--claude-worker-reason"):
        hw_run.check_claude_worker(plan, "implementation", None)
    substituted = {**plan, "substituted_from": {"agent": "glm-pi", "model": "glm-5.3"}, "substitution_reason": "limit"}
    assert hw_run.check_claude_worker(substituted, "implementation", None)["allowed"]
    assert hw_run.check_claude_worker(plan, "review", None) is None  # not a claude worker launch
    assert hw_run.check_claude_worker(hw_run.resolve_plan("glm-pi", task_mode="implementation"), "implementation", None) is None
    for record in impl_records(10, 1):
        hw_scores.append_record(record)
    with pytest.raises(hw_run.ClaudeWorkerRefused) as err:
        hw_run.check_claude_worker(substituted, "implementation", None)
    assert err.value.payload["reason"] == "claude_worker_share"


@pytest.mark.parametrize("cli", ["codex", "claude"])
def test_review_sandbox_mounts_worktree_read_only(monkeypatch, tmp_path, cli):
    home = tmp_path / "home"
    home.mkdir()
    (home / ("." + cli)).mkdir()
    if cli == "claude":
        versions = home / ".local" / "share" / "claude" / "versions"
        versions.mkdir(parents=True)
        binary = versions / "1.0.0"
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o700)  # Match a private executable even under the service umask.
        bin_dir = home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "claude").symlink_to(binary)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(hw_run, "_host_home", lambda: home)
    work = tmp_path / "work"
    work.mkdir()
    job = tmp_path / "job"
    job.mkdir()
    args = hw_run.bwrap_prefix(("pasta", "bwrap"), cli, work, job)
    assert ["--ro-bind", str(work), str(work)] in [args[i:i + 3] for i in range(len(args))]
    assert "--overlay-src" in args and str(home / ("." + cli)) in args


def test_codex_review_argv_is_read_only(tmp_path):
    plan = {"cli": "codex", "resolved_model_id": "gpt-6.2-sol", "native_effort_token": "medium"}
    assert hw_run.argv_for(plan, "inspect", workspace=tmp_path, task_mode="review") == [
        "codex", "exec", "-s", "read-only", "-c", 'approval_policy="never"',
        "-c", "features.hooks=false",
        "-m", "gpt-6.2-sol", "-c", "model_reasoning_effort=medium", "-C", str(tmp_path),
        "--json", "inspect"]


def test_codex_review_neutralizes_host_hooks_in_overlay(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "hooks.json").write_text('{"hooks":{"UserPromptSubmit":[{"hooks":[{"type":"command","command":"exit 2"}]}]}}')
    work = tmp_path / "repo"
    work.mkdir()
    job = tmp_path / "job"
    job.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(hw_run, "_host_home", lambda: home)
    monkeypatch.setattr(hw_run, "_host_addresses", lambda: [])
    monkeypatch.setattr(hw_run, "SYSTEM_RO", ())
    monkeypatch.setattr(hw_run, "HOME_RO", ())
    hw_run.bwrap_prefix(("pasta", "bwrap"), "codex", work, job)
    overlay_hooks = job / "overlay" / "0" / "upper" / "hooks.json"
    assert overlay_hooks.is_file()
    assert overlay_hooks.read_text(encoding="utf-8").strip() == '{"hooks": {}}'


def test_codex_read_only_policy_falls_back_when_permission_profile_disabled():
    assert hw_run._codex_read_only_policy({
        "permission_profile": {"type": "disabled"},
        "sandbox_policy": {"type": "read-only"},
    }) is True
    assert hw_run._codex_read_only_policy({
        "permission_profile": {"type": "disabled"},
        "sandbox_policy": {"type": "danger-full-access"},
    }) is False


def test_codex_read_only_policy_accepts_managed_restricted_read_only():
    assert hw_run._codex_read_only_policy({
        "sandbox_policy": {"type": "read-only"},
        "permission_profile": {
            "type": "managed",
            "file_system": {
                "type": "restricted",
                "entries": [{"path": {"type": "special", "value": {"kind": "root"}}, "access": "read"}],
            },
            "network": "restricted",
        },
    }) is True
    # Negative controls: write access, enabled network, empty entries must fail closed
    assert hw_run._codex_read_only_policy({
        "permission_profile": {
            "type": "managed",
            "file_system": {
                "type": "restricted",
                "entries": [
                    {"path": {"type": "special", "value": {"kind": "root"}}, "access": "read"},
                    {"path": "/tmp", "access": "write"},
                ],
            },
            "network": "restricted",
        },
    }) is False
    assert hw_run._codex_read_only_policy({
        "permission_profile": {
            "type": "managed",
            "file_system": {
                "type": "restricted",
                "entries": [{"path": {"type": "special", "value": {"kind": "root"}}, "access": "read"}],
            },
            "network": "enabled",
        },
    }) is False
    assert hw_run._codex_read_only_policy({
        "permission_profile": {
            "type": "managed",
            "file_system": {"type": "restricted", "entries": []},
            "network": "restricted",
        },
    }) is False
    # Review regression controls: network_access=True, explicit empty permission_profile, mode+write
    assert hw_run._codex_read_only_policy({
        "permission_profile": {"type": "disabled"},
        "sandbox_policy": {"type": "read-only", "network_access": True},
    }) is False
    assert hw_run._codex_read_only_policy({
        "permission_profile": {},
        "sandbox_policy": {"type": "read-only"},
    }) is False
    assert hw_run._codex_read_only_policy({
        "permission_profile": {
            "type": "managed",
            "mode": "read-only",
            "network": "restricted",
            "file_system": {
                "type": "restricted",
                "entries": [{"path": "/tmp", "access": "write"}],
            },
        },
    }) is False


def test_claude_review_argv_is_read_only():
    plan = {"cli": "claude", "resolved_model_id": "claude-opus-5-5", "native_effort_token": "high"}
    assert hw_run.argv_for(plan, "inspect", task_mode="review") == [
        "claude", "-p", "--output-format", "json",
        "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
        "--permission-mode", "plan",
        "--disallowedTools", "Edit,Write,NotebookEdit,MultiEdit", "--no-session-persistence",
        "--model", "claude-opus-5-5", "--effort", "high", "inspect"]


def test_agy_default_model_accepts_explicit_low_effort(canon):
    plan = hw_run.resolve_plan("agy", effort="low", task_mode="review")
    assert plan["resolved_model_id"] == "gemini-4-neon-low" and plan["requested_effort"] == "low"


def test_claude_review_json_stdout_proves_model(tmp_path):
    plan = {"cli": "claude", "requested_effort": None, "native_effort_token": None,
            "resolved_model_id": "claude-haiku-5-5", "task_mode": "review"}
    stdout = ('{"type":"result","result":"ok","session_id":"s1","is_error":false,'
              '"modelUsage":{"claude-haiku-5-5":{}}}\n')
    verdict = hw_run.classify("claude", 0, stdout, "", None)
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path, ["SANDBOX"])
    assert result["status"] == "ok" and proof["model_match"] is True


@pytest.mark.parametrize("cli,reported,reason", [
    ("codex", "gpt-other", "model_mismatch"),
    ("codex", None, "model_unverified"),
    ("claude", "gpt-other", "model_mismatch"),
    ("claude", None, "model_unverified"),
])
def test_runtime_proof_fails_closed(tmp_path, cli, reported, reason):
    plan = {"cli": cli, "requested_effort": None, "native_effort_token": None,
            "resolved_model_id": "expected"}
    result, _ = hw_run.verify_runtime(plan, {"status": "ok", "reported_model": reported}, {}, tmp_path)
    assert (result["status"], result["reason"]) == ("failed", reason)


@pytest.mark.parametrize("model,effort,reason", [
    ("gpt-6.2-sol", "high", None),
    ("wrong", "high", "model_unverified"),
    ("gpt-6.2-sol", "low", "effort_unverified"),
])
def test_codex_rollout_proves_runtime(tmp_path, model, effort, reason):
    home = tmp_path / "codex"
    sessions = home / "sessions/2026/11/30"
    sessions.mkdir(parents=True)
    (sessions / "rollout-2026-thread-1.jsonl").write_text("\n".join(json.dumps(x) for x in [
        {"type": "session_meta", "payload": {"id": "thread-1"}},
        {"type": "turn_context", "payload": {"model": model, "effort": effort}},
    ]))
    output = '\n'.join(json.dumps(x) for x in [
        {"type": "thread.started", "thread_id": "thread-1"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
        {"type": "turn.completed"},
    ])
    verdict = hw_run.classify("codex", 0, output, "", None)
    plan = {"cli": "codex", "requested_effort": "high", "native_effort_token": "high",
            "resolved_model_id": "gpt-6.2-sol"}
    result, proof = hw_run.verify_runtime(plan, verdict, {"CODEX_HOME": str(home)}, tmp_path)
    assert result.get("reason") == reason
    if reason is None:
        assert proof["model_match"] is True and proof["observed_effort"] == "high"


@pytest.mark.parametrize("agent,model,kind", [("sol-codex", "gpt-6.2-sol", None),
                                              ("astra-codex", "gpt-6.3-astra", "render")])
def test_codex_fake_exec_uses_rollout_and_final_file(canon, monkeypatch, tmp_path, agent, model, kind):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "codex-home"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
    fake(bin_dir, "codex", r'''
        while [ $# -gt 0 ]; do
          case "$1" in -o) output="$2"; shift;; esac
          shift
        done
        mkdir -p "$CODEX_HOME/sessions/2026/11/30"
        printf '%s\n' '{"type":"session_meta","payload":{"id":"abc-123"}}' '{"type":"turn_context","payload":{"model":"MODEL","effort":"high"}}' > "$CODEX_HOME/sessions/2026/11/30/rollout-2026-abc-123.jsonl"
        printf 'done' > "$output"
        printf '%s\n' '{"type":"thread.started","thread_id":"abc-123"}' '{"type":"item.completed","item":{"type":"agent_message","text":""}}' '{"type":"turn.completed"}'
    '''.replace("MODEL", model))
    result = hw_run.run_task(agent, "hello", model=model, effort="high", workdir=work,
                             task_mode="implementation", kind=kind)
    assert result["status"] == "ok" and result["answer"] == "done"
    assert result["runtime_proof"]["model_match"] is True
    assert result["runtime_proof"]["effort_match"] is True


def test_codex_turn_without_agent_message_is_a_failed_empty_answer(canon, monkeypatch, tmp_path):
    """Чеканка #741: turn.completed без agent_message и с пустым -o файлом — пустой ответ,
    не успех: status failed, reason incomplete, answer пустой."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "codex-home"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
    fake(bin_dir, "codex", r'''
        while [ $# -gt 0 ]; do
          case "$1" in -o) output="$2"; shift;; esac
          shift
        done
        mkdir -p "$CODEX_HOME/sessions/2026/11/30"
        printf '%s\n' '{"type":"session_meta","payload":{"id":"abc-123"}}' '{"type":"turn_context","payload":{"model":"gpt-6.2-sol","effort":"high"}}' > "$CODEX_HOME/sessions/2026/11/30/rollout-2026-abc-123.jsonl"
        printf '' > "$output"
        printf '%s\n' '{"type":"thread.started","thread_id":"abc-123"}' '{"type":"turn.completed","usage":{"input_tokens":0,"output_tokens":0}}'
    ''')
    result = hw_run.run_task("sol-codex", "hello", workdir=work, task_mode="implementation")
    assert result["status"] == "failed" and result["reason"] == "incomplete"
    assert result["answer"] == ""


def test_codex_completed_turn_reports_answer_and_session():
    events = [
        {"type": "thread.started", "thread_id": "thread-1"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
        {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}},
    ]
    output = "\n".join(json.dumps(event) for event in events)
    result = hw_run.classify("codex", 0, output, "", None)
    assert result["status"] == "ok"
    assert result["answer"] == "done"
    assert result["session_id"] == "thread-1"


def test_codex_error_cannot_be_overridden_by_later_completion():
    events = [{"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
              {"type": "error", "message": "failed"}, {"type": "turn.completed"}]
    output = "\n".join(json.dumps(event) for event in events)
    assert hw_run.classify("codex", 0, output, "", None)["status"] == "failed"


def test_claude_json_result_reports_model_and_session():
    output = json.dumps({"type": "result", "result": "done", "session_id": "s1",
                         "is_error": False, "modelUsage": {"claude-sonnet-5-5": {}}})
    result = hw_run.classify("claude", 0, output, "", None)
    assert result["status"] == "ok"
    assert result["answer"] == "done"
    assert result["session_id"] == "s1"
    assert result["reported_model"] == "claude-sonnet-5-5"


def test_codex_rollout_checks_all_turns_and_review_confinement(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    output = "\n".join(json.dumps(x) for x in [
        {"type": "thread.started", "thread_id": "thread-2"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
        {"type": "turn.completed"},
    ])
    verdict = hw_run.classify("codex", 0, output, "", None)
    plan = {"cli": "codex", "requested_effort": "high", "native_effort_token": "high",
            "resolved_model_id": "gpt-6.2-sol", "task_mode": "review"}

    def write_rollout(events):
        home = tmp_path / "codex-h"
        sessions = home / "sessions/2026/12/01"
        sessions.mkdir(parents=True, exist_ok=True)
        path = sessions / "rollout-2026-thread-2.jsonl"
        path.write_text("\n".join(json.dumps(e) for e in events))
        return {"CODEX_HOME": str(home)}

    # Good 2-turn review rollout passes and captures providers/read_only_verified
    ro = {"type": "managed", "mode": "managed", "network": "restricted", "root": "read"}
    good_env = write_rollout([
        {"type": "session_meta", "payload": {"id": "thread-2", "cwd": str(work)}},
        {"type": "turn_context", "payload": {
            "model": "gpt-6.2-sol", "effort": "high", "model_provider": "openai",
            "approval_policy": "never", "permission_profile": ro, "cwd": str(work),
        }},
        {"type": "turn_context", "payload": {
            "model": "gpt-6.2-sol", "effort": "high", "model_provider": "openai",
            "approval_policy": "never", "permission_profile": ro, "cwd": str(work),
        }},
    ])
    ok_res, ok_proof = hw_run.verify_runtime(plan, verdict, good_env, work)
    assert ok_res["status"] == "ok" and ok_proof["read_only_verified"] is True
    assert ok_proof["observed_models"] == ["gpt-6.2-sol"]
    assert ok_proof["observed_providers"] == ["openai"]
    facts = hw_run.confined_review_facts({**ok_res, "confinement": "bwrap_read_only", "mode": "review",
                                          "runtime_proof": ok_proof})
    assert facts["vendor_families"] == ["gpt"] and facts["read_only_verified"] is True

    # Turn 2 switching models fails closed even if turn 1 matched
    bad_turn_env = write_rollout([
        {"type": "session_meta", "payload": {"id": "thread-2", "cwd": str(work)}},
        {"type": "turn_context", "payload": {
            "model": "gpt-6.2-sol", "effort": "high", "approval_policy": "never",
            "permission_profile": ro, "cwd": str(work),
        }},
        {"type": "turn_context", "payload": {
            "model": "gpt-6.1-terra", "effort": "high", "approval_policy": "never",
            "permission_profile": ro, "cwd": str(work),
        }},
    ])
    r_switch, _ = hw_run.verify_runtime(plan, verdict, bad_turn_env, work)
    assert (r_switch["status"], r_switch["reason"]) == ("failed", "model_mismatch")

    # Non-read-only policy or interactive approval in review mode fails closed
    bad_policy_env = write_rollout([
        {"type": "session_meta", "payload": {"id": "thread-2", "cwd": str(work)}},
        {"type": "turn_context", "payload": {
            "model": "gpt-6.2-sol", "effort": "high", "approval_policy": "on-request",
            "permission_profile": {"type": "workspace-write"}, "cwd": str(work),
        }},
    ])
    r_pol, _ = hw_run.verify_runtime(plan, verdict, bad_policy_env, work)
    assert (r_pol["status"], r_pol["reason"]) == ("failed", "read_only_unverified")

    # Wrong cwd in review mode fails closed
    wrong_cwd = str(tmp_path / "elsewhere")
    wrong_cwd_env = write_rollout([
        {"type": "session_meta", "payload": {"id": "thread-2", "cwd": wrong_cwd}},
        {"type": "turn_context", "payload": {
            "model": "gpt-6.2-sol", "effort": "high", "approval_policy": "never",
            "permission_profile": ro, "cwd": wrong_cwd,
        }},
    ])
    r_cwd, _ = hw_run.verify_runtime(plan, verdict, wrong_cwd_env, work)
    assert (r_cwd["status"], r_cwd["reason"]) == ("failed", "read_only_unverified")
