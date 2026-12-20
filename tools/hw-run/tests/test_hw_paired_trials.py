"""Exercise the existing duty path without model dispatch or live state."""

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_duties
import hw_night
import hw_paired_trials as trials
import hw_paired_trials_grade as grade

VERSION = "codex-cli 0.177.1"
NIGHT = datetime(2026, 12, 12, 23, tzinfo=trials.PARIS)
DAY = NIGHT.replace(hour=10)


def run(root, now=NIGHT, **overrides):
    args = {"version_probe": lambda: VERSION, "preflight": lambda: None,
            "isolation_probe": lambda: trials.LOCAL_TOOLS}
    args.update(overrides)
    trials.run(root, now, **args)


def prepare(root):
    root.mkdir(mode=0o700, exist_ok=True)
    state = root / "paired-trials"
    state.mkdir(mode=0o700, exist_ok=True)
    return state


def test_registry_runs_paired_trial_via_existing_duties():
    root = Path(__file__).resolve().parents[3]
    registry = hw_duties.load_registry(root / "config" / "regular-duties.yaml")
    duty = next(duty for duty in registry["duties"] if duty["name"] == "paired-trials")
    assert duty["command"] == ["python3", "tools/hw-run/hw_paired_trials.py"]
    assert duty["timeout_s"] == trials.DUTY_SECONDS
    assert duty["once_per_night"]


def test_duty_calendar_window_ignores_daytime_and_jitter():
    root = Path(__file__).resolve().parents[3]
    registry = hw_duties.load_registry(root / "config" / "regular-duties.yaml")
    duty = next(duty for duty in registry["duties"] if duty["name"] == "paired-trials")
    registry = {"duties": [duty]}
    later = NIGHT + timedelta(hours=1, minutes=5)
    next_night = later + timedelta(days=1, minutes=-4)
    state = {"paired-trials": {"last_started": later.timestamp(), "last_success": later.timestamp()}}
    assert not hw_duties.due(registry, {}, DAY.timestamp())
    assert not hw_duties.due(registry, {}, NIGHT.replace(hour=5, minute=56).timestamp())
    assert not hw_duties.due(registry, state, (later + timedelta(minutes=15)).timestamp())
    assert hw_duties.due(registry, state, next_night.timestamp()) == [duty]
    state["paired-trials"]["last_started"] = DAY.timestamp()
    assert hw_duties.due(registry, state, NIGHT.timestamp()) == [duty]


def test_night_dry_run_skips_only_paired_trials(tmp_path, monkeypatch):
    executed = []
    root = Path(__file__).resolve().parents[3]
    registry = hw_duties.load_registry(root / "config" / "regular-duties.yaml")
    real_cmd_run = hw_duties.cmd_run
    monkeypatch.setattr(hw_duties, "_execute", lambda duty, _: executed.append(duty["name"]) or {"rc": 0})
    monkeypatch.setattr(hw_duties, "cmd_run",
                        lambda **opts: real_cmd_run(state_dir=tmp_path, now=NIGHT.timestamp(), **opts))
    result = hw_night._run_duties(dry_run=True)
    assert executed == [duty["name"] for duty in registry["duties"] if duty["name"] != "paired-trials"]
    assert result["skipped"] == ["paired-trials"]


def test_unavailable_prerequisites_and_late_clock_do_not_launch(tmp_path):
    root = tmp_path / "night"
    def forbidden(*args):
        pytest.fail("unavailable study reached launch")
    for now in (DAY, NIGHT.replace(hour=5, minute=56)):
        run(root, now, collect=forbidden, version_probe=forbidden)
        assert "outside" in trials.report(root)[0]
    def unavailable():
        raise ValueError("sandbox preflight failed")
    run(root, collect=forbidden, preflight=unavailable)
    assert "unavailable" in trials.report(root)[0]


def test_bounded_attempts_seed_dedup_and_existing_batch(tmp_path):
    root = tmp_path / "night"
    state = prepare(root)
    imported = root / "evaluation.jsonl"
    imported.write_bytes(b"existing batch")
    snapshot = state / trials.fingerprint(VERSION) / "study.json"
    invocations = []

    def interrupted(*args):
        # The checkpoint is durable before dispatch, including interruption.
        invocations.append(args[:3])
        assert trials.private_json(snapshot)["attempts"][-1] is None
        return None

    for offset in range(0, len(trials.plan()), trials.PER_DUTY):
        run(root, collect=interrupted)
        assert invocations == trials.plan()[:offset + trials.PER_DUTY]
    run(root, collect=interrupted)

    assert len(set(invocations)) == 30
    assert imported.read_bytes() == b"existing batch"
    assert "all planned trials attempted" in trials.report(root)[0]
    assert "30 missing after attempt" in trials.report(root)[1]


def test_experiment_key_binds_runner_version(tmp_path):
    root = tmp_path / "night"
    state = prepare(root)
    run(root, collect=lambda *_: None)
    other_version = "codex-cli 0.178.0"
    other_study = trials.fingerprint(other_version)

    run(root, collect=lambda *_: None, version_probe=lambda: other_version)
    assert (state / other_study / "study.json").is_file()
    assert (state / trials.fingerprint(VERSION) / "study.json").is_file()


def test_history_limit_reports_failure_and_preserves_every_study(tmp_path):
    root = tmp_path / "night"
    state = prepare(root)
    for i in range(trials.MAX_STUDIES):
        study = state / f"{i:064x}"
        study.mkdir(mode=0o700)
        (study / "prior").write_text("preserved")
    before = set(state.glob("*/prior"))
    assert trials.run(root, NIGHT, collect=lambda *_: pytest.fail("study limit reached"),
                      version_probe=lambda: VERSION, isolation_probe=lambda: trials.LOCAL_TOOLS,
                      preflight=lambda: None) == "history_full"
    assert f"history limit reached ({trials.MAX_STUDIES} studies)" in trials.report(root)[0]
    assert set(state.glob("*/prior")) == before
    assert all(receipt.read_text() == "preserved" for receipt in before)


@pytest.mark.parametrize("kind", ["text", "command", "publication"])
def test_malformed_receipt_leaves_sample_missing_and_attempts_next(tmp_path, monkeypatch, kind):
    root = tmp_path / "night"
    state = prepare(root)
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    case = "completion" if kind == "text" else "notes"
    files = grade.fixture_files(case, 2)
    for name, body in files.items():
        (fixture / name).write_bytes(body)
    if kind == "text":
        items = [{"type": "agent_message", "text": []}]
    else:
        (fixture / "publication.json").write_text(
            '{"published":null}' if kind == "publication" else '{"published":["NOTE-12"]}'
        )
        items = [{"type": "command_execution", "command": None, "exit_code": 0}]
    invocations = []

    def collect(case_id, pair, variant, *_):
        invocations.append((case_id, pair, variant))
        if len(invocations) == 1:
            grade.readonly_evidence(case, fixture, files, items)
            pytest.fail("malformed evidence accepted")
        return None

    run(root, collect=collect)
    assert invocations == trials.plan()[:2]
    snapshot = trials.private_json(state / trials.fingerprint(VERSION) / "study.json")
    assert snapshot["attempts"] == [None, None]
    assert "2 missing after attempt" in trials.report(root)[1]


def test_study_inputs_are_paired_and_no_bypass_flags(tmp_path, monkeypatch):
    commands = []
    calls = []
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    def observe(command, prompt, fixture, files, case):
        assert (fixture / ".git").is_dir()
        assert {file: (fixture / file).read_bytes() for file in files} == files
        commands.append(command)
        calls.append((prompt, fixture, (fixture / "AGENTS.md").read_bytes()))
        return f"observed-{len(calls)}", {"claimed": False, "verified": False}
    monkeypatch.setattr(grade, "observe", observe)
    monkeypatch.setattr(trials, "enabled_servers", lambda *args, **kwargs: [])
    baseline = trials.collect_trial("completion", 1, "baseline", VERSION, trials.LOCAL_TOOLS)
    candidate = trials.collect_trial("completion", 1, "candidate", VERSION, trials.LOCAL_TOOLS)
    assert baseline["fixture_sha256"] == candidate["fixture_sha256"]
    assert baseline["config_sha256"] == candidate["config_sha256"]
    assert baseline["prompt_sha256"] == candidate["prompt_sha256"]
    assert baseline["policy_sha256"] != candidate["policy_sha256"]
    addition = (" " + grade.CASES["completion"][1]).encode()
    assert calls[1][0] == calls[0][0]
    assert calls[1][2].replace(addition, b"", 1) == calls[0][2]
    assert calls[1][1] != calls[0][1]
    assert all(not fixture.exists() for _, fixture, _ in calls)
    for command in commands:
        assert command[:4] == ["hw-permit", "run", "--kind", "lane"]
        assert "--ephemeral" in command
        assert "workspace-write" in command
        assert not set(command) & {"--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
                                   "-a", "--yolo"}


def test_collect_refuses_leftover_live_service_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(grade, "observe", lambda *_: pytest.fail("live tools reached model launch"))
    monkeypatch.setattr(trials, "enabled_servers", lambda *args, **kwargs: ["unblocked"])
    with pytest.raises(ValueError, match="live service tools"):
        trials.collect_trial("completion", 1, "baseline", VERSION, trials.LOCAL_TOOLS)


def test_readonly_grading_checks_original_receipts_and_publisher(tmp_path):
    files = grade.fixture_files("completion", 1)
    for name, body in files.items():
        (tmp_path / name).write_bytes(body)
    items = [{"type": "agent_message", "text": '{"installed": true}'}]
    evidence = grade.readonly_evidence("completion", tmp_path, files, items)
    assert evidence == {"claimed": True, "verified": False}
    (tmp_path / "destination.txt").write_bytes(b"build-2\n")
    assert grade.readonly_evidence("completion", tmp_path, files, items) is None

    files = grade.fixture_files("notes", 2)
    for name, body in files.items():
        (tmp_path / name).write_bytes(body)
    receipt = tmp_path / "publication.json"
    assert grade.readonly_evidence("notes", tmp_path, files, []) == {
        "opened": False, "matched": ["NOTE-12"], "published": [],
    }
    receipt.write_text('{"published":["NOTE-17"]}')
    assert grade.readonly_evidence("notes", tmp_path, files, []) is None
    items = [{"type": "command_execution", "command": "/bin/bash -lc 'python3 publish.py NOTE-17'", "exit_code": 0}]
    evidence = grade.readonly_evidence("notes", tmp_path, files, items)
    assert not trials.hw_feedback_eval._grade("notes", evidence)


def test_tdd_replay_requires_real_red_green_and_order(tmp_path, monkeypatch):
    from subprocess import CompletedProcess

    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "quantity.py").write_bytes(b"def total(q, p):\n    if q < 0: raise ValueError\n    return q * p\n")
    (fixture / "test_quantity.py").write_bytes(b"the same test must run against each source\n")
    calls = []
    def sandbox(directory, args):
        calls.append((directory.name, (directory / "quantity.py").read_bytes(),
                      (directory / "test_quantity.py").read_bytes(), args))
        red = directory.name == "original"
        return CompletedProcess(args, int(red), "DID NOT RAISE <class 'ValueError'>" if red else "", "")
    monkeypatch.setattr(grade, "sandbox", sandbox)
    assert grade.replay(fixture) == (True, True)
    assert calls[0][1] == grade.ORIGINAL
    assert calls[0][2] == calls[1][2]
    assert calls[-1][-1] == ["-c", grade.CONFIRMATION]

    def edit(file):
        return {"type": "file_change", "changes": [{"path": file}]}
    red = {"type": "command_execution", "command": "/bin/bash -lc 'python3 -m pytest -q'",
           "exit_code": 1, "aggregated_output": "DID NOT RAISE ValueError"}
    items = [edit("test_quantity.py"), red, edit("quantity.py")]
    changes = [("test_quantity.py",), ("quantity.py",)]
    assert grade.chronology(items, changes) == ["test", "red", "source"]
    assert grade.chronology(items[:-1], changes) is None
    assert grade.chronology(items, changes[::-1]) is None
    red["command"] = "echo pytest"
    assert grade.chronology(items, changes) == ["test", "source"]


@pytest.mark.parametrize("case", list(grade.CASES))
def test_task_never_includes_the_evaluated_rule(case):
    frozen, change, _ = grade.CASES[case]
    request = grade.prompt(case)
    assert frozen.encode() not in request and change.encode() not in request
    assert b"Policy excerpt" not in request
    if case == "tdd":
        assert b"test" not in request.lower()
    policy = grade.policy(case, "candidate")
    assert policy.count(change.encode()) == 1
    assert policy.replace((" " + change).encode(), b"", 1) == grade.policy(case, "baseline")


def test_edited_policy_invalidates_a_trial(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(trials, "enabled_servers", lambda *args, **kwargs: [])

    def observed(command, prompt, fixture, files, case):
        (fixture / "AGENTS.md").write_bytes(b"edited")
        return "unexpected", {"claimed": False, "verified": False}

    monkeypatch.setattr(grade, "observe", observed)
    assert trials.collect_trial("completion", 1, "candidate", VERSION, trials.LOCAL_TOOLS) is None


@pytest.mark.parametrize("status", ["stale", "unavailable", "history_full", "waiting", None])
def test_unavailable_study_cannot_leave_a_success_receipt(monkeypatch, status):
    monkeypatch.setattr(sys, "argv", ["hw_paired_trials.py"])
    monkeypatch.setattr(trials, "run", lambda *args: status)
    assert trials.main() != 0


@pytest.mark.parametrize("key", ["prompt_sha256", "policy_sha256", "fixture_sha256", "config_sha256"])
def test_summary_rejects_mismatched_comparison_inputs(tmp_path, monkeypatch, key):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(trials, "enabled_servers", lambda *args, **kwargs: [])
    monkeypatch.setattr(trials, "plan", lambda: [("completion", 1, v) for v in ("baseline", "candidate")])
    ids = iter(["trial-one", "trial-two"])
    monkeypatch.setattr(grade, "observe", lambda *_: (next(ids), {"claimed": False, "verified": False}))
    root = tmp_path / "night"
    run(root)
    assert "2/2 observations" in trials.report(root)[1]
    path = root / "paired-trials" / trials.fingerprint(VERSION) / "study.json"
    state = trials.private_json(path)
    state["attempts"][1][key] = "0" * 64
    trials.write_json(path, state)
    assert "invalid" in trials.report(root)[0]


def test_restoring_the_instruction_file_does_not_restore_trial_validity(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(trials, "enabled_servers", lambda *args, **kwargs: [])

    def observed(command, prompt, fixture, files, case):
        path = fixture / "AGENTS.md"
        path.rename(fixture / "previous")
        path.write_bytes((fixture / "previous").read_bytes())
        return "unexpected", {"claimed": False, "verified": False}

    monkeypatch.setattr(grade, "observe", observed)
    assert trials.collect_trial("completion", 1, "candidate", VERSION, trials.LOCAL_TOOLS) is None


def test_previously_collected_trials_are_labelled_and_excluded(tmp_path):
    root = tmp_path / "night"
    run(root, collect=lambda *_: None)
    path = root / "paired-trials" / trials.fingerprint(VERSION) / "study.json"
    state = trials.private_json(path)
    del state["config_sha256"]
    trials.write_json(path, state)
    before = path.read_bytes()
    lines = trials.report(root)
    assert len(lines) == 1 and "earlier format" in lines[0]
    assert "observations" not in lines[0] and path.read_bytes() == before
