"""Ticket 08 at the normal CLI seams, with private homes and no model calls."""
import datetime as dt
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from test_hw_review import World

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def cli(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    home = tmp_path / "h"
    binaries = home / ".local/bin"
    binaries.mkdir(parents=True)
    shell_bin = tmp_path / "caller-bin"
    shell_bin.mkdir()
    python = shell_bin / "python3"
    # A symlink outside the venv loses the interpreter's adjacent pyvenv.cfg.
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    python.chmod(0o700)
    env = {"HOME": str(home), "PATH": f"{shell_bin}:{binaries}:/usr/bin:/bin",
           "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}

    def run(name, *args):
        executable = binaries / name if name in ("hw-review", "hw-merge") else ROOT / "bin" / name
        # 120 с: под дневной нагрузкой (11.12: три полных набора и два исполнителя
        # одновременно) запуск CLI не укладывался в 30 с — 6 ложных падений; проверяется
        # результат, а не скорость.
        return subprocess.run([str(executable), *map(str, args)], cwd=tmp_path,
                              env=env, capture_output=True, text=True, timeout=120)

    for name in ("hw-review", "hw-merge"):
        (binaries / name).symlink_to(ROOT / "bin" / name)
    return world, home, run


@pytest.mark.parametrize("agent,authors,policy,expected", [
    ("sol-pi", "glm,gpt", (), "same vendor"),
    ("agy", "glm,gemini", (), "same vendor"),
    ("glm-oc", "gemini,unknown", (), "author families"),
    ("glm-oc", "gemini,auto", (), "author families"),
    ("glm-oc", "", (), "author families"),
    ("glm-oc", "gemini", ("--review-risk", "security"), "Codex"),
    ("agy", "gpt", ("--review-risk", "security"), "Opus"),
    ("gemini-4-neon", "gpt", ("--review-risk", "security"), "--opus-unavailable"),
    ("gemini-4-neon", "gpt", ("--review-risk", "security", "--opus-unavailable"), None),
    ("gemini-4-neon", "gpt,claude", ("--review-risk", "security"), None),
    ("sol-pi", "glm", ("--review-risk", "security"), None),
])
def test_exact_task_plans_check_all_author_families(cli, agent, authors, policy, expected):
    world, home, run = cli
    proc = run("hw-run", "task", "--agent", agent, "--task-mode", "review", "--workdir", world.repo,
               "--review-author-families", authors, *policy, "--plan-only", "Review this change.")
    assert proc.returncode == (2 if expected else 0), proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    if expected:
        assert expected in data["reason"]
    else:
        assert data["journal"]["agent"] == agent
        assert data["journal"]["review_admission"] == {
            "author_families": sorted(authors.split(",")),
            "risks": ["security"], "opus_unavailable": "--opus-unavailable" in policy,
        }
    assert not (home / ".local/state/hw-run/jobs").exists()


NATIVE_FAKE = '''\
import json, os, sqlite3, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
assert not {"--dangerously-skip-permissions", "--approve", "--auto"}.intersection(args)
assert os.statvfs(Path.cwd()).f_flag & os.ST_RDONLY
common = subprocess.check_output(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True).strip()
assert os.statvfs(common).f_flag & os.ST_RDONLY
head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
answer = "ВЕРДИКТ: ПРИНЯТО\\nSHA: " + head

def emit(event):
    print(json.dumps(event), flush=True)

if CLI == "pi":
    assert args[args.index("--mode") + 1] == "rpc"
    assert json.loads(sys.stdin.readline())["type"] == "prompt"
    message = {"role": "assistant", "model": MODEL, "provider": "openai-codex", "thinkingLevel": "high",
               "stopReason": "stop", "content": [{"type": "text", "text": answer}]}
    emit({"type": "session", "id": "ses_review"})
    emit({"type": "message_end", "message": message})
    emit({"type": "agent_end", "messages": [message]})
    emit({"type": "agent_settled", "aborted": False})
    # RPC remains open until the caller consumes agent_settled and closes stdin.
    assert sys.stdin.read() == ""
elif CLI == "agy":
    db_path = Path.home() / ".gemini/antigravity-cli/conversations/ses_review.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    def _varint(value):
        out = bytearray()
        while True:
            byte = value & 0x7F
            value >>= 7
            out.append(byte | (0x80 if value else 0))
            if not value:
                return bytes(out)

    def _gen_row(name):  # protobuf: field 3 (generation setup) -> field 28 = model id
        sub = _varint((28 << 3) | 2) + _varint(len(name)) + name
        return _varint((3 << 3) | 2) + _varint(len(sub)) + sub

    with sqlite3.connect(db_path) as db:
        for table in ("gen_metadata", "executor_metadata"):
            db.execute(f"CREATE TABLE {table} (data BLOB)")
            if FAULT == "executor-only" and table == "gen_metadata":
                continue
            # executor rows (text, helper lists) are never model evidence: an old-style blob
            value = b"\\x01" + MODEL.encode() + b"\\x02"
            if table == "gen_metadata":
                value = _gen_row(MODEL.encode())
                if FAULT == "unobserved-generation":
                    value = b"\\x01unknown-model\\x02"  # no generation-setup entry
                if FAULT == "mixed-generation":
                    value += _gen_row(b"gemini-4-neon-high")
            db.execute(f"INSERT INTO {table} VALUES (?)", (value,))
    emit({"status": "SUCCESS", "conversation_id": "ses_review", "response": answer})
else:
    assert "--standalone" in args
    db_path = Path.home() / ".local/share/opencode/test-session.json"
    provider, model = MODEL.split("/")

    def _opencode_export(session="ses_review"):
        # the real opencode 2.4.1 session export shape (see
        # tools/hw-run/tests/fixtures/opencode-2.4.1-export.sanitized.json): flat
        # type=user/assistant/idle messages, the model on the assistant generations,
        # per-message session ids are not written (a foreign one is refused)
        info = {"id": "ses_other" if FAULT == "foreign-session" else session,
                "model": {"providerID": provider, "id": model, "variant": "high"}}
        generation = {"type": "assistant", "id": "msg_review_assistant",
                      "model": {"providerID": provider, "id": model, "variant": "high"},
                      "agent": "build", "finish": "stop"}
        second = {**generation, "id": "msg_review_assistant_2"}
        if FAULT == "foreign-assistant":
            second["sessionID"] = "ses_other"
        messages = [{"type": "user", "id": "msg_review_user"}]
        if FAULT != "default-only":
            messages += [generation, second]
        messages.append({"type": "idle", "id": "msg_review_idle", "outcome": "succeeded"})
        return json.dumps({"info": info, "messages": messages})

    if args[:2] == ["session", "export"]:
        assert args[-2] == "--standalone"
        session = args[-1]
        print(_opencode_export(session))
        sys.exit(1 if FAULT == "bad-export-exit" else 0)
    assert args[:2] == ["run", "--standalone"]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_text(_opencode_export())
    emit({"type": "text", "sessionID": "ses_review", "part": {"text": answer}})
    emit({"type": "step_finish", "sessionID": "ses_review", "part": {"reason": "stop"}})
'''


def program(home, name, body):
    path = home / ".local/bin" / name
    path.write_text("#!/usr/bin/python3\n" + body, encoding="utf-8")
    path.chmod(0o700)


def native_fake(home, backend, model, fault=None):
    for subdir in (".gemini", ".local/share/opencode"):
        (home / subdir).mkdir(parents=True, exist_ok=True)
    program(home, backend, f"CLI={backend!r}\nMODEL={model!r}\nFAULT={fault!r}\n" + NATIVE_FAKE)


@pytest.mark.parametrize("agent,backend,model,fault", [
    ("agy", "agy", "gemini-4-neon-low", None),
    ("agy", "agy", "gemini-4-neon-low", "unobserved-generation"),
    ("agy", "agy", "gemini-4-neon-low", "executor-only"),
    ("agy", "agy", "gemini-4-neon-low", "mixed-generation"),
    ("glm-oc", "opencode2", "zai-coding-plan/glm-5.4", None),
    ("glm-oc", "opencode2", "zai-coding-plan/glm-5.4", "default-only"),
    ("glm-oc", "opencode2", "zai-coding-plan/glm-5.4", "foreign-session"),
    ("glm-oc", "opencode2", "zai-coding-plan/glm-5.4", "foreign-assistant"),
    ("glm-oc", "opencode2", "zai-coding-plan/glm-5.4", "bad-export-exit"),
])
def test_exact_task_exports_native_generation_facts_before_overlay_cleanup(cli, agent, backend, model, fault):
    world, home, run = cli
    native_fake(home, backend, model, fault)
    proc = run("hw-run", "task", "--agent", agent, "--task-mode", "review", "--workdir", world.repo,
               "--review-author-families", "deepseek", "--timeout", "10", "Review this change.")
    result = json.loads(proc.stdout)
    assert proc.returncode == (1 if fault else 0), proc.stdout + proc.stderr
    job = Path(result["job_dir"])
    assert not (job / "overlay").exists()
    if fault:
        assert result["reason"] == "model_unverified"
        assert "native_review" not in result.get("runtime_proof", {})
    else:
        assert result["head_start"] == result["head_end"] == world.head
        assert result["runtime_proof"]["native_review"] == {
            "source": "agy_conversation" if backend == "agy" else "opencode_session_export",
            "session_id": "ses_review",
            # agy observes one generation row (gen_metadata); opencode's export holds two
            "models": [model] if backend == "agy" else [model, model],
        }


@pytest.mark.parametrize("route,backend,model,policy", [
    ("sol-pi", "pi", "gpt-6.2-sol", ("--author-family", "claude", "--review-risk", "security")),
    ("agy", "agy", "gemini-4-neon-low", ("--author-family", "glm")),
    ("gemini-4-neon", "agy", "gemini-4-neon-high",
     ("--author-family", "gpt", "--review-risk", "security", "--opus-unavailable")),
    ("glm-5.4", "opencode2", "zai-coding-plan/glm-5.4", ("--author-family", "gemini")),
])
def test_installed_review_and_merge_cli_share_exact_runner_evidence(cli, route, backend, model, policy):
    world, home, run = cli
    native_fake(home, backend, model)
    program(home, "python3", 'raise SystemExit("review must keep the entrypoint interpreter")\n')
    # Use a linked worktree: the native CLI checks readonly mount flags on both roots.
    worktree = world.repo.with_name("wt")
    world.git("update-ref", "refs/remotes/origin/main", world.head)
    world.git("worktree", "add", "-qb", "review-me", str(worktree))
    world.repo = worktree
    (worktree / ".github").mkdir()
    (worktree / ".github/merge-gate.toml").write_text('required = ["check"]\n')
    world.git("add", ".github")
    world.git("commit", "-qm", "review candidate")
    head = world.git("rev-parse", "HEAD").strip()
    authors = [policy[1]]
    if route == "sol-pi":
        state = home / ".local/state/hw-run"
        jobs = state / "jobs"
        # mkdir(parents=True) applies its mode only to the leaf. The motor checks
        # both the state directory and jobs root before it starts a reviewer.
        state.mkdir(mode=0o700, parents=True)
        jobs.mkdir(mode=0o700)
        writer = jobs / "job-writer"
        writer.mkdir(mode=0o700)
        (writer / "result.json").write_text(json.dumps({
            "mode": "implementation", "status": "ok", "agent": "glm-oc", "head_end": head,
            "model_key": "zai-coding-plan/glm-5.4",
            "runtime_proof": {"observed_models": ["zai-coding-plan/glm-5.4"]},
        }))
        policy = (*policy, "--author-job", writer.name)
        authors.append("glm")
    options = ("--repo", worktree, "--state", world.state, *policy)
    review = run("hw-review", *options, "--brief", world.brief, "--reviewer", route)
    if review.returncode:
        # The public wrapper intentionally withholds native output. These jobs are private
        # fixtures, so a failed assertion can report the motor's outcome without a transcript.
        records = [json.loads(path.read_text()) for path in
                   (home / ".local/state/hw-run/jobs").glob("job-*/result.json")]
        outcomes = [{key: result.get(key) for key in ("agent", "status", "reason", "rc", "elapsed_s")}
                    for result in records]
        pytest.fail(f"{review.stdout}{review.stderr}\nFixture job outcomes: {outcomes!r}")
    receipt = json.loads(review.stdout)
    assert receipt["sha"] == head and receipt["reviewer"]["model"] == model
    job = home / ".local/state/hw-run/jobs" / receipt["reviewer"]["job_id"]
    assert not (job / "overlay").exists()
    assert not list(job.glob("attempt-*"))
    assert receipt["review_context"]["author_families"] == authors
    packet = next(world.state.rglob("*.hw-run.json"))
    evidence = json.loads(packet.read_text())
    assert evidence["proof"]["observed_models"] == [model]
    assert evidence["proof"]["vendor_families"] == [receipt["reviewer"]["family"]]
    assert evidence["proof"]["read_only_verified"] is True
    assert evidence["result"]["review_admission"] == {
        k: receipt["review_context"][k] for k in ("author_families", "risks", "opus_unavailable")
    }
    job.rename(home / "completed-run")  # merge must replay after runner retention expires

    def gh(sha):
        pr = {"headRefOid": sha, "baseRefName": "main", "mergeStateStatus": "CLEAN",
              "statusCheckRollup": [{"name": "check", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
        program(home, "gh", 'import os, sys\nassert sys.argv[1:4] == ["pr", "view", "1"]\n'
                f'assert os.getcwd() == {str(worktree)!r}\nprint({json.dumps(pr)!r})\n')

    gh(head)
    decision = run("hw-merge", *options, "--observe", "--pr", "1")
    assert decision.returncode == 0 and f"head {head} ({route})" in decision.stdout, decision.stdout + decision.stderr
    if route == "sol-pi":
        pruned = writer.rename(home / "pruned-writer")
        denied = run("hw-merge", *options, "--observe", "--pr", "1")
        assert denied.returncode != 0 and "author evidence is unavailable" in denied.stdout, denied.stdout + denied.stderr
        pruned.rename(writer)
    if route == "agy":
        path = packet.with_name(f"{head}.json")
        original = path.read_bytes()
        for field in ("author_families", "declared_families"):
            receipt["review_context"][field] = ["gpt"]
        path.write_text(json.dumps(receipt))
        denied = run("hw-merge", "--repo", worktree, "--state", world.state, "--author-family", "gpt",
                     "--observe", "--pr", "1")
        assert denied.returncode == 1 and "admission" in denied.stdout, denied.stdout + denied.stderr
        path.write_bytes(original)
    world.git("commit", "--allow-empty", "-qm", "new SHA, same tree")
    gh(world.git("rev-parse", "HEAD").strip())
    decision = run("hw-merge", *options, "--observe", "--pr", "1")
    assert decision.returncode == 1 and "нет квитанции ревью" in decision.stdout, decision.stdout + decision.stderr


def test_exact_task_refuses_blocked_quota_instead_of_substituting(cli):
    world, home, run = cli
    program(home, "agy", 'raise AssertionError("must not launch")\n')
    now = dt.datetime.now(dt.timezone.utc)
    folder = home / ".local/state/hw-run"
    folder.mkdir(mode=0o700, parents=True)
    limits = folder / "limits.json"
    limits.write_text(json.dumps({"gemini-4-neon-low": {"reset_date": str(now.date() + dt.timedelta(days=1)),
                      "job_id": "job-quota", "noticed_at": now.isoformat()}}))
    limits.chmod(0o600)
    proc = run("hw-run", "task", "--agent", "agy", "--task-mode", "review", "--workdir", world.repo,
               "--review-author-families", "glm", "Review this change.")
    assert proc.returncode == 2 and "quota blocked; no substitution" in proc.stdout, proc.stdout + proc.stderr
    assert not list((folder / "jobs").glob("job-*"))


@pytest.mark.parametrize("mode", ["task", "advise"])
def test_exact_route_does_not_retry_rate_limit(cli, mode):
    world, home, run = cli
    program(home, "opencode2", 'import sys\nassert sys.argv[1:3] == ["run", "--standalone"]\n'
            'print(\'429: {"code":"1302","message":"rate limit"}\', file=sys.stderr)\nsys.exit(1)\n')
    policy = ("--task-mode", "review", "--review-author-families", "gemini") if mode == "task" else ("--shell", "codex")
    proc = run("hw-run", mode, "--agent", "glm-oc", *policy, "--workdir", world.repo,
               "--timeout", "10", "Review this change.")
    result = json.loads(proc.stdout)
    assert proc.returncode == 1 and result["rate_limit_code"] == "1302", proc.stdout + proc.stderr
    job = Path(result["job_dir"])
    assert "attempts" not in result and not list(job.glob("attempt-*"))
    assert json.loads((job / "status.json").read_text())["state"] == "failed"


@pytest.mark.parametrize("kind,field", [("reviewer", "review_admission"), ("advisor", "advisor_source_vendor")])
def test_exact_route_refuses_switch_without_creating_request(cli, kind, field):
    _, home, run = cli
    job = home / ".local/state/hw-run/jobs/job-exact"
    job.mkdir(mode=0o700, parents=True)
    pid = os.getpid()
    start = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    (job / "status.json").write_text(json.dumps({"state": "running", "rpc": True,
                                                "runner_pid": pid, "runner_start": start}))
    (job / "request.json").write_text(json.dumps({"agent": "sol-pi", "task_mode": "review",
                                                 field: "claude" if kind == "advisor" else {}}))
    proc = run("hw-run", "switch", "job-exact", "--model-key", "astra", "--wait", "0.1")
    assert proc.returncode == 2 and f"exact {kind} cannot be switched" in proc.stdout, proc.stdout + proc.stderr
    assert {path.name for path in job.iterdir()} <= {"request.json", "status.json", ".lock"}
