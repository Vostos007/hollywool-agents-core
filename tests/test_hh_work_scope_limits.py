"""Slices 3-4 of the work dispatcher: the change-scope gate and the limits.


Contract pinned here:
- the scope gate runs IN the quarantine before `_promote` (import) and AGAIN
  in the private clone before any push (publish/recovery, verify_scope);
  exactly ONE ordinary commit on the base (parent = base, no merge, no
  gitlink), no deletions, no exec/symlink/binary types, no forbidden paths
  (CI/migrations/images/units/install/deploy/env/secrets/keys/locks/agent
  files), at most 10 files and 600 changed lines, and no complaint data
  (phones/e-mails/cards, the existing pii.py detector) in the commit
  message or the added lines → else `refused` with the scope-* reason:
  no push, no PR, NOTHING in the staff thread, one owner digest line;
- a recovery line with built_sha passes the SAME gate; a private copy that
  cannot be checked (missing clone, unknown object) → `failed`
  `scope-unverified`, never published;
- the daily budget ([work] daily_cap, default 4; broken = 4; 0 = none):
  claims per Europe/Paris calendar day, counted atomically in
  claim_work_run; over the cap the item waits `queued` (reason daily-cap),
  no attempt spent; the next Paris day launches again; a retried failure
  counts as a new launch;
- the open-PR ceiling ([work] max_open_prs, default 2; broken = 2):
  open bot PRs (hh/work-*, drafts included) per repo from
  `gh pr list --state open --json headRefName`; on the ceiling or a gh
  error the item waits (open-prs / open-pr-lookup), no attempt spent;
- the circuit breaker: ONLY system failures (BREAKER_REASONS) build the
  streak; 3 in a row across items trip the slice-1 stop flag (actor
  `breaker`) + ONE owner notice; substantive outcomes never move it; a
  successful proposed resets it; `ходы пуск` resumes and resets;
- `ход заново <id>` (owner/Svetlana DM, whole message): a terminal
  no-change/cancelled/failed/refused item with NO PR for its branch goes
  back to `queued` with attempts/built fully reset; anything else (a
  stranger, a thread, a published branch, a gh error) is refused with a
  clear reply; every attempt is audited.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.test_hh_listener import OWNER, make_listener
from tests.test_hh_ticket import INTAKE, REPO, FakeGh, admitted_store, create
from tests.test_hh_workrun import (
    SHA, FakeBundleGit, FakeLauncher, FakeWorkGh, fake_worker_user, make_dispatcher,
    ticket_for,
)
from tests.test_hh_workrun_r3 import TIP
from tools.hh import commands, workrun

class _Box:
    """Coordinator-inbox test double: records (key, title, body)."""

    def __init__(self, sink):
        self._sink = sink

    def submit(self, key, title, body):
        self._sink.append((key, title, list(body)))
        return True


SVETLANA = _HH_APPROVER
STAFF = "U12345678"
PARIS = ZoneInfo("Europe/Paris")


# --- the real-git harness (slice 3) -------------------------------------------

def real_git_harness(tmp_path, monkeypatch):
    """A local bare origin + a prepared hand-off + a worker tree on the base
    (the r3 end-to-end shape): the scope gate runs against REAL git."""
    clean_env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"],
                 "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                 "LC_ALL": "C"}

    def git(*argv, cwd=None):
        return subprocess.run(["git", *argv], cwd=cwd, env=clean_env,
                              capture_output=True, check=True)

    origin = tmp_path / "origin.git"
    git("init", "-q", "--bare", str(origin))
    seed = tmp_path / "seed"
    git("init", "-q", str(seed))
    (seed / "f.txt").write_text("one\n", encoding="utf-8")
    git("-c", "user.email=ci@demo.invalid", "-c", "user.name=ci",
        "add", "f.txt", cwd=str(seed))
    git("-c", "user.email=ci@demo.invalid", "-c", "user.name=ci",
        "commit", "-qm", "one", cwd=str(seed))
    # a second commit on main: the base is its tip, so a worker branch off
    # an OLDER main commit is a real, constructible case
    (seed / "g.txt").write_text("seed\n", encoding="utf-8")
    git("-c", "user.email=ci@demo.invalid", "-c", "user.name=ci",
        "add", "g.txt", cwd=str(seed))
    git("-c", "user.email=ci@demo.invalid", "-c", "user.name=ci",
        "commit", "-qm", "prep", cwd=str(seed))
    git("branch", "-M", "main", cwd=str(seed))
    git("push", "-q", str(origin), "main:main", cwd=str(seed))
    monkeypatch.setattr(workrun, "repo_url", lambda repo: str(origin))
    fake_worker_user(monkeypatch, uid=os.getuid())

    side = workrun.BundleGitSide(runner=workrun.CommandRunner(), root=tmp_path / "workruns")
    import pwd

    worker_user = pwd.getpwuid(os.getuid()).pw_name
    side.reset_handoff(1, 1, worker_user=worker_user)
    handoff = Path(side.prepare("example/demo", 1, complaint_text=b"",
                                worker_user=worker_user))
    base = (handoff / "in" / "base.sha").read_text(encoding="utf-8").strip()
    worker = tmp_path / "worker"
    git("clone", "-q", str(handoff / "in" / "base.bundle"), str(worker))
    git("checkout", "-q", "-b", "hh/work-1", cwd=str(worker))
    return side, handoff, base, worker, git


def worker_commit(git, worker, message, *, add=True):
    if add:
        git("-c", "user.email=worker@demo.invalid", "-c", "user.name=worker",
            "add", "-A", cwd=str(worker))
    git("-c", "user.email=worker@demo.invalid", "-c", "user.name=worker",
        "commit", "-qm", message, cwd=str(worker))


def leave_bundle(git, worker, handoff, base):
    git("bundle", "create", str(handoff / "out" / "1" / "work.bundle"),
        f"{base}..hh/work-1", cwd=str(worker))


def restart_branch(git, worker, base):
    """Move the worker branch back to the base for a second attempt."""
    git("reset", "-q", "--hard", base, cwd=str(worker))


def import_result(side, base):
    tip, detail = side.import_branch("example/demo", 1, "hh/work-1",
                                     worker_user="hh-worker", attempt=1)
    return tip, detail


# --- slice 3, item 1: exactly ONE ordinary commit -----------------------------

def test_two_commits_are_refused_scope_commits(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
    worker_commit(git, worker, "two")
    (worker / "g.txt").write_text("three\n", encoding="utf-8")
    worker_commit(git, worker, "three")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-commits")


def test_merge_commit_is_refused_scope_commits(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    git("checkout", "-q", "-b", "side", cwd=str(worker))
    (worker / "side.txt").write_text("side\n", encoding="utf-8")
    worker_commit(git, worker, "side work")
    git("checkout", "-q", "hh/work-1", cwd=str(worker))
    git("-c", "user.email=worker@demo.invalid", "-c", "user.name=worker",
        "merge", "-q", "--no-ff", "-m", "merge side", "side", cwd=str(worker))
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-commits")


def test_gitlink_submodule_is_refused_scope_commits(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    # a gitlink entry without .gitmodules: enough for the diff to show mode 160000
    git("update-index", "--add", "--cacheinfo", f"160000,{base},vendor/dep",
        cwd=str(worker))
    worker_commit(git, worker, "vendor dep", add=False)
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-commits")


def test_branch_off_older_main_is_refused_at_import(tmp_path, monkeypatch):
    # a branch off an OLDER main commit cannot even build a valid thin bundle
    # against the recorded base: the prerequisite/ancestor layers refuse it
    # before the gate — either way, nothing is promoted or published
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    older = subprocess.run(["git", "rev-parse", "HEAD~1"], cwd=str(worker),
                           capture_output=True, check=False).stdout.decode().strip()
    assert older and older != base
    git("checkout", "-q", "-B", "hh/work-1", older, cwd=str(worker))
    (worker / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
    worker_commit(git, worker, "two")
    leave_bundle(git, worker, handoff, base)
    tip, detail = import_result(side, base)
    assert tip is None and detail in ("bundle-prereq", "bundle-ancestor", "scope-commits")


# --- slice 3, item 2: forbidden paths, types, deletions, ceilings --------------

FORBIDDEN_PATHS = [
    ".github/workflows/example.yml", # .github/**
    ".github/checks/compiles.py",   # .github/checks/**
    "checks/run.py",                # checks/** at the root
    "src/checks/verify.py",         # any CI-gate/check tree
    ".gitlab-ci.yml",               # CI config
    "app/migrations/0001.py",       # **/migrations/**
    "alembic/env.py",               # **/alembic/**
    "Dockerfile",                   # image
    "deploy/Dockerfile.prod",       # image anywhere
    "docker-compose.yml",           # compose
    "deploy/manifest.yaml",         # **/deploy/**
    "install/setup.sh",             # **/install/**
    "install.sh",                   # the install entry itself
    "ops/hh.service",               # **/*.service
    "ops/hh.timer",                 # **/*.timer
    ".env.local",                   # .env*
    "config/.env",                  # .env* anywhere
    "secrets/token.txt",            # **/secrets/**
    "certs/server.pem",             # **/*.pem
    "keys/id_rsa.key",              # **/*.key
    "poetry.lock",                  # lock files
    "package-lock.json",
    "src/Cargo.lock",
    ".gitmodules",
    ".gitattributes",
    "CODEOWNERS",
    "AGENTS.md",
    "docs/CLAUDE.md",
    ".claude/settings.json",
    ".codex/config.toml",
    ".cursor/rules.md",
]


@pytest.mark.parametrize("path", FORBIDDEN_PATHS)
def test_forbidden_path_is_refused_scope_path(tmp_path, monkeypatch, path):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    target = worker / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x\n", encoding="utf-8")
    worker_commit(git, worker, "touch")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-path")


def test_deletion_is_refused_scope_delete(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    git("rm", "-q", "f.txt", cwd=str(worker))
    worker_commit(git, worker, "remove", add=False)
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-delete")


def test_binary_file_is_refused_scope_type(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "blob.bin").write_bytes(b"\x00\x01\x02\xff")
    worker_commit(git, worker, "binary")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-type")


def test_exec_bit_is_refused_scope_type(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "f.txt").chmod(0o755)
    (worker / "f.txt").write_text("one\nexec\n", encoding="utf-8")
    worker_commit(git, worker, "exec")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-type")


def test_new_executable_file_is_refused_scope_type(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    script = worker / "run.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    worker_commit(git, worker, "script")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-type")


def test_symlink_is_refused_scope_type(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "link").symlink_to("f.txt")
    worker_commit(git, worker, "link")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-type")


def test_exactly_ten_files_pass_and_eleven_refuse(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    for index in range(10):
        (worker / f"ok{index}.py").write_text("x\n", encoding="utf-8")
    worker_commit(git, worker, "ten files")
    leave_bundle(git, worker, handoff, base)
    tip, detail = import_result(side, base)
    assert detail is None and tip  # exactly the ceiling passes
    restart_branch(git, worker, base)
    for index in range(11):
        (worker / f"ok{index}.py").write_text("x\n", encoding="utf-8")
    worker_commit(git, worker, "eleven")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-size")


def test_exactly_600_lines_pass_and_601_refuse(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "big.py").write_text("".join(f"line {i}\n" for i in range(600)),
                                   encoding="utf-8")
    worker_commit(git, worker, "600 lines")
    leave_bundle(git, worker, handoff, base)
    tip, detail = import_result(side, base)
    assert detail is None and tip  # exactly the ceiling passes
    restart_branch(git, worker, base)
    (worker / "big.py").write_text("".join(f"line {i}\n" for i in range(601)),
                                   encoding="utf-8")
    worker_commit(git, worker, "601")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-size")


# --- slice 3, item 3: the complaint-data leak ----------------------------------

def test_phone_in_commit_message_is_refused_scope_pii(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
    worker_commit(git, worker, "звоните +7 999 123-45-67")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-pii")


def test_email_in_added_line_is_refused_scope_pii(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "f.txt").write_text("one\nпочта alice@example.invalid\n", encoding="utf-8")
    worker_commit(git, worker, "contact")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-pii")


def test_card_in_added_line_is_refused_scope_pii(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "f.txt").write_text("карта 4111111111111111\n", encoding="utf-8")
    worker_commit(git, worker, "card")
    leave_bundle(git, worker, handoff, base)
    assert import_result(side, base) == (None, "scope-pii")


def test_clean_change_passes_the_gate_with_real_git(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
    worker_commit(git, worker, "fix: two")
    leave_bundle(git, worker, handoff, base)
    tip, detail = import_result(side, base)
    assert detail is None and isinstance(tip, str) and tip != base


# --- slice 3, item 1 (scripted): the parents check pins the base exactly -------

def test_scripted_parents_mismatch_is_scope_commits(tmp_path, monkeypatch):
    # the scripted runner answers count=1 but parents ≠ [tip, base]
    from tests.test_hh_workrun_r3 import OTHER, make_real_git as r3_make_real_git

    fake_worker_user(monkeypatch, uid=os.getuid())
    git, runner = r3_make_real_git(tmp_path, **{
        "--parents": {"exit": 0, "stdout": f"{TIP} {OTHER}\n".encode(),
                      "stderr": b"", "timeout": False}})
    from tests.test_hh_workrun_r3 import seed_handoff

    seed_handoff(git, "example/demo", 1)
    tip, detail = git.import_branch("example/demo", 1, "hh/work-1",
                                    worker_user="hh-worker", attempt=1)
    assert (tip, detail) == (None, "scope-commits")


# --- slice 3, item 4: the publish/recovery re-check (verify_scope) -------------

def test_verify_scope_passes_on_the_private_copy_real_git(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
    worker_commit(git, worker, "fix: two")
    leave_bundle(git, worker, handoff, base)
    tip, detail = import_result(side, base)
    assert detail is None
    # the recovery line: the SAME gate, re-run in the private clone on the
    # exact SHA the row saved at built
    assert side.verify_scope("example/demo", tip) is None


def test_verify_scope_refuses_a_bad_tip_present_in_the_private_copy(tmp_path, monkeypatch):
    # whatever put a bad commit into the private clone, the publish line
    # re-checks the SHA the row carries and refuses before any push
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
    worker_commit(git, worker, "fix: two")
    leave_bundle(git, worker, handoff, base)
    tip, detail = import_result(side, base)
    assert detail is None
    restart_branch(git, worker, base)
    (worker / "ops").mkdir(exist_ok=True)
    (worker / "ops" / "hh.service").write_text("[Unit]\n", encoding="utf-8")
    worker_commit(git, worker, "bad")
    bad = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(worker),
                         capture_output=True, check=False).stdout.decode().strip()
    private = tmp_path / "workruns" / "private" / "example__demo.git"
    git("-C", str(private), "fetch", "--no-tags", str(worker), f"+{bad}:refs/hh/import/9")
    assert side.verify_scope("example/demo", tip) is None          # the built one passes
    assert side.verify_scope("example/demo", bad) == "scope-path"  # the bad one refuses


def test_verify_scope_unknown_sha_is_unverified(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    assert side.verify_scope("example/demo", "f" * 40) == "scope-unverified"
    assert side.verify_scope("example/../../demo", "f" * 40) == "scope-unverified"


def test_verify_scope_missing_private_copy_is_unverified(tmp_path, monkeypatch):
    side, handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    (worker / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
    worker_commit(git, worker, "fix: two")
    leave_bundle(git, worker, handoff, base)
    tip, detail = import_result(side, base)
    assert detail is None
    import shutil

    shutil.rmtree(tmp_path / "workruns" / "private" / "example__demo.git")
    assert side.verify_scope("example/demo", tip) == "scope-unverified"


# --- slice 3, items 3-5 at the dispatcher: refusal wiring -----------------------

def built_row(st):
    row = st.work_item(INTAKE, "10.0")
    branch = f"hh/work-{row['id']}"
    assert st.claim_work_run(row["id"], branch, now=10.0, turn_deadline=20000.0)
    assert st.mark_work_built(row["id"], sha=SHA, now=11.0)
    return st.work_item(INTAKE, "10.0")


def test_scope_refusal_at_import_is_terminal_without_publish(tmp_path, monkeypatch):
    from tests.test_hh_listener import FakePoster

    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    poster = FakePoster()
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(import_detail="scope-path")
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git, poster=poster)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("refused", "scope-path", 1)
    assert not any(call[0] == "push" for call in git.calls)   # no push
    assert gh.create_pr_calls == []                           # no PR
    assert poster.posts == []                                 # nothing in the staff thread
    (digest,) = st.watch_queue_items()                        # the owner digest line
    assert (digest["channel"], digest["ts"]) == (INTAKE, "10.0-refused")
    assert "scope-path" in digest["summary"] and "issue #101" in digest["summary"]


@pytest.mark.parametrize("detail", ["scope-commits", "scope-delete", "scope-type",
                                    "scope-size", "scope-pii"])
def test_every_scope_refusal_word_is_refused_not_failed(tmp_path, monkeypatch, detail):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    git = FakeBundleGit(import_detail=detail)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, git=git)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("refused", detail)


def test_restart_with_built_sha_re_runs_the_gate_before_publish(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(tip=SHA, verify_detail="scope-pii")
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git)
    dispatcher.reconcile()  # the restart path: built row → publish → the gate
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["reason"]) == ("refused", "scope-pii")
    assert not any(call[0] == "push" for call in git.calls)
    assert gh.create_pr_calls == []


def test_publish_gate_unavailable_private_copy_fails_scope_unverified(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(tip=SHA, verify_detail="scope-unverified")
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["reason"]) == ("failed", "scope-unverified")
    assert not any(call[0] == "push" for call in git.calls)
    assert gh.create_pr_calls == []


def test_publish_passes_the_gate_and_pushes(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = built_row(st)
    git = FakeBundleGit(tip=SHA)  # verify_detail None: the gate passes
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, git=git)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "proposed"
    assert ("verify-scope", REPO, SHA) in git.calls      # the gate ran before the push
    assert ("push", REPO, row["id"], SHA, f"hh/work-{row['id']}") in git.calls


# --- slice 4: the daily launch budget -------------------------------------------

def admit_n(tmp_path, count, *, gh=None):
    """`count` admitted complaint threads with created tickets and work items."""
    eng, st, *_ = make_listener(tmp_path, gh=gh)
    for index in range(count):
        ts = f"1{index}.0"
        event = {"type": "message", "channel": INTAKE, "channel_type": "channel",
                 "ts": ts, "user": "USTAFF1", "text": "баллы не начисли"}
        assert eng.handle_envelope(f"E{index + 1}", event) == "queued"
    st.pop_batch("loyalty-intake")
    github = FakeGh()  # one GitHub: every issue has its own number
    for index in range(count):
        st.open_turn(f"T{index + 1}", "loyalty-intake",
                     [[INTAKE, f"1{index}.0", "USTAFF1"]], now="2026-11-22",
                     authority="report")
        assert ticket_for(st, github, f"T{index + 1}", f"1{index}.0")["ok"]
    return eng, st


def test_paris_day_start_crosses_dst_and_counts_calendar_days():
    # 2026-03-29: Paris enters summer time at 02:00 — that day is 23 h long
    before = datetime(2026, 3, 28, 12, 0, tzinfo=PARIS).timestamp()
    after = datetime(2026, 3, 30, 12, 0, tzinfo=PARIS).timestamp()
    assert workrun.paris_day_start(before) == datetime(2026, 3, 28, tzinfo=PARIS).timestamp()
    assert workrun.paris_day_start(after) == datetime(2026, 3, 30, tzinfo=PARIS).timestamp()
    assert workrun.paris_day_start(after) - workrun.paris_day_start(before) == 47 * 3600.0


def test_daily_cap_fifth_launch_waits_until_the_next_paris_day(tmp_path, monkeypatch):
    from tests.test_hh_workrun import WORK_ROUTES

    fake_worker_user(monkeypatch)
    _eng, st = admit_n(tmp_path, 5)
    clock = {"t": datetime(2026, 1, 16, 12, 0, tzinfo=PARIS).timestamp()}
    dispatcher, _, _ = make_dispatcher(
        tmp_path, st=st, gh=FakeWorkGh(prs=[]), git=FakeBundleGit(tip=SHA),
        now=lambda: clock["t"], routes=WORK_ROUTES)
    for _ in range(4):
        assert dispatcher.run_once() is True           # 4 launches of the day
    # the 5th launch of the SAME Paris day: no claim, no attempt spent
    assert dispatcher.run_once() is False
    row = st.work_item(INTAKE, "14.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("queued", "daily-cap", 0)
    # the next calendar day in Europe/Paris: the launch goes through
    clock["t"] += 86400.0
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "14.0")
    assert (row["state"], row["attempts"]) == ("proposed", 1)


def test_a_retried_failure_spends_a_new_launch(tmp_path, monkeypatch):
    from tests.test_hh_workrun import WORK_ROUTES

    fake_worker_user(monkeypatch)
    _eng, st = admit_n(tmp_path, 2)
    clock = {"t": datetime(2026, 2, 1, 10, 0, tzinfo=PARIS).timestamp()}
    routes = {**WORK_ROUTES, "work": {**WORK_ROUTES["work"], "daily_cap": 2}}
    git = FakeBundleGit(import_detail="no-bundle")
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, routes=routes, git=git,
                                       now=lambda: clock["t"])
    dispatcher.run_once()  # claim 1: no bundle → one bounded retry
    dispatcher.run_once()  # claim 2 (the RETRY): terminal failure
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"]) == ("failed", 2)
    # the day's budget of 2 went to the retry: the second item never starts
    assert dispatcher.run_once() is False
    other = st.work_item(INTAKE, "11.0")
    assert (other["state"], other["reason"], other["attempts"]) == ("queued", "daily-cap", 0)


def test_zero_daily_cap_launches_nothing(tmp_path, monkeypatch):
    from tests.test_hh_workrun import WORK_ROUTES

    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    routes = {**WORK_ROUTES, "work": {**WORK_ROUTES["work"], "daily_cap": 0}}
    launcher = FakeLauncher()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, routes=routes, launcher=launcher,
                                       git=FakeBundleGit(tip=SHA))
    assert dispatcher.run_once() is False
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("queued", "daily-cap", 0)
    assert launcher.calls == []


def test_claim_work_run_counts_the_day_atomically(tmp_path):
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    day = 2000.0
    assert st.claim_work_run(row["id"], "hh/work-1", now=day, day_start=day, daily_cap=1)
    assert st.requeue_work_item(row["id"], reason="retry", now=day)
    # the same day: the cap refuses, the claim row count stays at 1
    assert st.claim_work_run(row["id"], "hh/work-1", now=day + 1, day_start=day,
                             daily_cap=1) is False
    assert st.work_item_by_id(row["id"])["attempts"] == 1
    assert st._db.execute("SELECT COUNT(*) FROM work_claims").fetchone()[0] == 1
    # the next day starts a fresh count
    assert st.claim_work_run(row["id"], "hh/work-1", now=day + 86400.0,
                             day_start=day + 86400.0, daily_cap=1)
    assert st.work_item_by_id(row["id"])["attempts"] == 2
    assert st._db.execute("SELECT COUNT(*) FROM work_claims").fetchone()[0] == 2
    # cap 0: never a claim, never an attempt
    assert st.requeue_work_item(row["id"], reason="retry", now=day + 86400.0)
    assert st.claim_work_run(row["id"], "hh/work-1", now=day + 2 * 86400.0,
                             day_start=day + 2 * 86400.0, daily_cap=0) is False
    assert st.work_item_by_id(row["id"])["attempts"] == 2


def test_daily_cap_config_shapes():
    from tools.hh import routing

    assert routing.WORK_DAILY_CAP == 4 and routing.WORK_MAX_OPEN_PRS == 2
    for routes in ({}, {"work": {}}, {"work": {"daily_cap": "junk"}},
                   {"work": {"daily_cap": None}}, {"work": {"daily_cap": -1}},
                   {"work": {"daily_cap": True}}, {"work": {"daily_cap": 4.5}}):
        assert routing.work_daily_cap(routes) == 4
        assert routing.work_max_open_prs(routes) == 2
    assert routing.work_daily_cap({"work": {"daily_cap": 0}}) == 0
    assert routing.work_daily_cap({"work": {"daily_cap": 7}}) == 7
    for routes in ({"work": {"max_open_prs": "junk"}}, {"work": {"max_open_prs": -2}},
                   {"work": {"max_open_prs": 1.5}}):
        assert routing.work_max_open_prs(routes) == 2
    assert routing.work_max_open_prs({"work": {"max_open_prs": 0}}) == 0
    assert routing.work_max_open_prs({"work": {"max_open_prs": 5}}) == 5


# --- slice 4: the open-PR ceiling -------------------------------------------------

def test_open_pr_ceiling_waits_without_spending_an_attempt(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    gh = FakeWorkGh(open_heads=["hh/work-7", "hh/work-8"])  # the ceiling (2) is reached
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh,
                                       git=FakeBundleGit(tip=SHA))
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("queued", "open-prs", 0)
    assert launcher.calls == [] and gh.create_pr_calls == []
    (probe,) = gh.open_pr_calls
    assert probe[:2] == ["pr", "list"] and "--state" in probe and "open" in probe


def test_a_gh_error_on_the_open_pr_list_waits(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    gh = FakeWorkGh(fail_open=True)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh,
                                       git=FakeBundleGit(tip=SHA))
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("queued", "open-pr-lookup", 0)
    assert launcher.calls == []


def test_foreign_open_prs_do_not_count_against_the_ceiling(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    gh = FakeWorkGh(open_heads=["feature/other", "dependabot/updates"] * 5)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=FakeBundleGit(tip=SHA))
    assert dispatcher.run_once() is True
    assert st.work_item(INTAKE, "10.0")["state"] == "proposed"


# --- slice 4: the circuit breaker ---------------------------------------------

class ScriptedGit(FakeBundleGit):
    """Per-item outcomes: ("fail", reason) | ("verdict", verdict) | ("tip", sha)."""

    def __init__(self, outcomes):
        super().__init__()
        self.outcomes = list(outcomes)

    def read_verdict(self, repo, item_id, worker_user="", *, attempt):
        self.calls.append(("verdict", repo, item_id, attempt))
        if self.outcomes and self.outcomes[0][0] == "verdict":
            _kind, verdict = self.outcomes.pop(0)
            return dict(verdict), None
        return None, "no-verdict"

    def import_branch(self, repo, item_id, branch, worker_user="", *, attempt):
        self.calls.append(("import", repo, item_id, branch, worker_user))
        outcome = self.outcomes.pop(0) if self.outcomes else ("fail", "quarantine-fsck")
        if outcome[0] == "tip":
            return outcome[1], None
        assert outcome[0] == "fail", "a verdict item must never reach import"
        return None, outcome[1]


def breaker_dispatcher(tmp_path, st, git, *, poster=None):
    from tests.test_hh_listener import AuditSpy

    notices = []
    dispatcher, _st, poster = make_dispatcher(tmp_path, st=st, git=git, gh=FakeWorkGh(prs=[]),
                                              poster=poster, audit=AuditSpy(),
                                              inbox=_Box(notices))
    return dispatcher, _st, poster, notices


def test_three_system_failures_trip_the_stop_crane_with_one_notice(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    _eng, st = admit_n(tmp_path, 3)
    git = ScriptedGit([("fail", "quarantine-fsck")] * 3)  # a system failure
    dispatcher, _, poster, notices = breaker_dispatcher(tmp_path, st, git)
    dispatcher.run_once()
    dispatcher.run_once()
    assert not st.work_runs_stopped()              # two failures: not yet
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 2.0
    dispatcher.run_once()
    assert st.work_runs_stopped()                   # the third trip: the slice-1 flag
    row = st._db.execute("SELECT user_id, stopped FROM work_runs_control_log").fetchone()
    assert row == (workrun.BREAKER_ACTOR, 1)        # the reason marker is the actor
    records = [rec[2][0] for rec in notices if "предохранител" in rec[2][0]]
    assert len(records) == 1 and OWNER not in records[0] and "ходы пуск" in records[0]
    (record,) = [rec for rec in dispatcher._audit.records if rec[0] == "work-breaker"]
    assert record[1]["reason"] == workrun.BREAKER_ACTOR
    # a queued item no longer launches: the flag blocks the claim
    assert st.claim_work_run(4, "hh/work-4", now=200.0, turn_deadline=99.0) is False


def test_no_change_between_failures_neither_resets_nor_increments(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    _eng, st = admit_n(tmp_path, 4)
    git = ScriptedGit([("fail", "deadline"), ("fail", "quarantine-fetch"),
                       ("verdict", {"outcome": "no-change", "reason": "data-issue"}),
                       ("fail", "work-turn")])
    dispatcher, _, _, _ = breaker_dispatcher(tmp_path, st, git)
    dispatcher.run_once()   # failure 1
    dispatcher.run_once()   # failure 2
    dispatcher.run_once()   # no-change in between: neither +1 nor reset
    assert st.work_item(INTAKE, "12.0")["state"] == "no-change"
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 2.0
    dispatcher.run_once()   # failure 3 → trips NOW, not earlier
    assert st.work_runs_stopped()
    assert st.work_item(INTAKE, "13.0")["state"] == "failed"


def test_successful_proposed_resets_the_streak(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    _eng, st = admit_n(tmp_path, 4)
    git = ScriptedGit([("fail", "quarantine-fsck"), ("tip", SHA),
                       ("fail", "work-turn"), ("fail", "deadline")])
    dispatcher, _, _, _ = breaker_dispatcher(tmp_path, st, git)
    dispatcher.run_once()   # failure 1
    dispatcher.run_once()   # a successful proposed: the streak resets
    assert st.work_item(INTAKE, "11.0")["state"] == "proposed"
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 0.0
    dispatcher.run_once()   # failure 1 (fresh count)
    dispatcher.run_once()   # failure 2
    assert not st.work_runs_stopped()   # two after the reset: no trip yet


def test_substantive_outcomes_never_trip_the_breaker(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    _eng, st = admit_n(tmp_path, 5)
    git = ScriptedGit([("fail", "pr-closed"), ("fail", "scope-unverified"),
                       ("fail", "push"), ("fail", "pr-ambiguous"),
                       ("fail", "built-sha")])
    dispatcher, _, _, _ = breaker_dispatcher(tmp_path, st, git)
    for _ in range(5):
        dispatcher.run_once()
    assert not st.work_runs_stopped()
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) is None


def test_resume_command_resets_the_streak_after_a_trip(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    eng, st = admit_n(tmp_path, 4)
    git = ScriptedGit([("fail", "quarantine-fsck")] * 4)
    dispatcher, _, _, _ = breaker_dispatcher(tmp_path, st, git)
    for _ in range(3):
        dispatcher.run_once()
    assert st.work_runs_stopped()
    # the existing resume command clears the flag AND the streak
    event = {"type": "message", "channel": "DOWNER", "channel_type": "im",
             "ts": "1.0", "user": OWNER, "text": "ходы пуск"}
    assert eng.handle_envelope("RES", event) == "work-runs-control"
    assert not st.work_runs_stopped()
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 0.0
    # the count starts fresh: one more system failure does not re-trip
    dispatcher.run_once()
    assert st.work_item(INTAKE, "13.0")["state"] == "failed"
    assert not st.work_runs_stopped()
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 1.0


# --- slice 4: `ход заново <id>` (the manual resumption) -------------------------

class TicketPrGh(FakeGh):
    """FakeGh (issue create for the ticket) plus the pr-list side of ход заново."""

    def __init__(self, prs=None, fail_pr=False):
        super().__init__()
        self.pr_rows = list(prs or [])
        self.fail_pr = fail_pr
        self.pr_list_calls = []

    def run(self, argv):
        if argv[:2] == ["pr", "list"]:
            self.pr_list_calls.append(list(argv))
            if self.fail_pr:
                return {"exit": 1, "stdout": b"", "stderr": b"gh: auth", "timeout": False}
            return {"exit": 0, "stdout": json.dumps(self.pr_rows).encode(),
                    "stderr": b"", "timeout": False}
        return super().run(argv)


def dm_event(*, user=OWNER, text, ts="1.0", thread_ts=None):
    event = {"type": "message", "channel": "DOWNER", "channel_type": "im",
             "ts": ts, "user": user, "text": text}
    if thread_ts is not None:
        event["thread_ts"] = thread_ts
    return event


def listener_with_work_item(tmp_path, *, gh=None):
    """A listener over a store with one claimed, terminal work item."""
    gh = gh if gh is not None else TicketPrGh()
    eng, st, poster, _runner, spy = make_listener(tmp_path, gh=gh)
    event = {"type": "message", "channel": INTAKE, "channel_type": "channel",
             "ts": "10.0", "user": "USTAFF1", "text": "баллы не начисли"}
    assert eng.handle_envelope("E1", event) == "queued"
    st.pop_batch("loyalty-intake")
    st.open_turn("T1", "loyalty-intake", [[INTAKE, "10.0", "USTAFF1"]],
                 now="2026-11-22", authority="report")
    assert ticket_for(st, gh, "T1", "10.0")["ok"]
    return eng, st, poster, spy


def test_match_work_retry_shapes():
    assert commands.match_work_retry("ход заново 12") == 12
    assert commands.match_work_retry("Ход заново 12!") == 12
    assert commands.match_work_retry("<@UBOT> ход заново 12") == 12
    assert commands.match_work_retry("ход заново 12,") == 12
    assert commands.match_work_retry("ход заново") is None
    assert commands.match_work_retry("ход заново 12 34") is None
    assert commands.match_work_retry("ход заново abc") is None
    assert commands.match_work_retry("пожалуйста, ход заново 12") is None
    # 18 цифр — максимум (SQLite INTEGER): 19 цифр — не команда повтора,
    # а не молчаливо обрезанный до 18 цифр чужой id.
    assert commands.match_work_retry(f"ход заново {'9' * 18}") == 999999999999999999
    assert commands.match_work_retry(f"ход заново {'9' * 19}") is None
    assert commands.match_work_retry(f"ход заново {'9' * 25}") is None


def test_work_retry_returns_a_no_change_item_to_queued(tmp_path):
    eng, st, poster, spy = listener_with_work_item(tmp_path)
    row = st.work_item(INTAKE, "10.0")
    item_id = row["id"]
    assert st.claim_work_run(item_id, f"hh/work-{item_id}", now=10.0, turn_deadline=99.0)
    assert st.no_change_work_item(item_id, reason="data-issue", now=11.0)
    assert eng.handle_envelope("ER", dm_event(text=f"ход заново {item_id}")) == "work-item-retry"
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["reason"], fresh["attempts"]) == ("queued", None, 0)
    assert fresh["branch"] is None and fresh["pr"] is None
    reply = poster.posts[-1][2]
    assert "снова в очереди" in reply and "сброшены" in reply
    assert any(kind == "work-item-retry" and fields.get("item") == item_id
               and fields.get("result") == "queued"
               for kind, fields in spy.records)


def test_work_retry_resets_the_built_fields_of_a_failed_item(tmp_path):
    eng, st, _poster, _spy = listener_with_work_item(tmp_path)
    row = st.work_item(INTAKE, "10.0")
    item_id = row["id"]
    branch = f"hh/work-{item_id}"
    assert st.claim_work_run(item_id, branch, now=10.0, turn_deadline=99.0)
    assert st.mark_work_built(item_id, sha=SHA, now=11.0)
    assert st.note_publish_attempt(item_id, now=12.0)
    assert st.fail_work_item(item_id, reason="push", now=13.0)
    assert eng.handle_envelope("ER", dm_event(text=f"ход заново {item_id}")) == "work-item-retry"
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "queued"
    assert fresh["built_at"] is None and fresh["built_sha"] is None
    assert fresh["push_attempts"] == 0 and fresh["turn_deadline"] is None
    assert fresh["attempts"] == 0 and fresh["candidate_sha"] is None


def test_work_retry_refuses_an_item_with_a_pr(tmp_path):
    gh = TicketPrGh(prs=[{"number": 3}])
    eng, st, poster, _spy = listener_with_work_item(tmp_path, gh=gh)
    row = st.work_item(INTAKE, "10.0")
    item_id = row["id"]
    assert st.claim_work_run(item_id, f"hh/work-{item_id}", now=10.0, turn_deadline=99.0)
    assert st.fail_work_item(item_id, reason="pr-create", now=12.0)
    assert eng.handle_envelope("ER", dm_event(text=f"ход заново {item_id}")) == "work-item-retry"
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["attempts"]) == ("failed", 1)   # unchanged
    reply = poster.posts[-1][2]
    assert "PR" in reply and "опубликована" in reply
    (pr_call,) = gh.pr_list_calls
    assert pr_call[:2] == ["pr", "list"] and pr_call[pr_call.index("--head") + 1] == f"hh/work-{item_id}"


def test_work_retry_refuses_when_gh_fails(tmp_path):
    gh = TicketPrGh(fail_pr=True)
    eng, st, poster, _spy = listener_with_work_item(tmp_path, gh=gh)
    row = st.work_item(INTAKE, "10.0")
    item_id = row["id"]
    assert st.claim_work_run(item_id, f"hh/work-{item_id}", now=10.0, turn_deadline=99.0)
    assert st.no_change_work_item(item_id, reason="data-issue", now=11.0)
    assert eng.handle_envelope("ER", dm_event(text=f"ход заново {item_id}")) == "work-item-retry"
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["attempts"]) == ("no-change", 1)  # unchanged
    assert "GitHub" in poster.posts[-1][2]


def test_work_retry_ignores_a_stranger_and_a_thread(tmp_path):
    eng, st, poster, _spy = listener_with_work_item(tmp_path)
    row = st.work_item(INTAKE, "10.0")
    item_id = row["id"]
    assert st.claim_work_run(item_id, f"hh/work-{item_id}", now=10.0, turn_deadline=99.0)
    assert st.no_change_work_item(item_id, reason="data-issue", now=11.0)
    # a stranger's DM is not the command: it never reaches the retry handler
    assert eng.handle_envelope("E9", dm_event(user=STAFF, text=f"ход заново {item_id}",
                                              ts="9.0")) != "work-item-retry"
    # the owner's command IN A THREAD is not the command either
    assert eng.handle_envelope("E8", dm_event(text=f"ход заново {item_id}", ts="8.0",
                                              thread_ts="7.0")) != "work-item-retry"
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["attempts"]) == ("no-change", 1)  # unchanged
    assert not any("заново" in post[2] for post in poster.posts)


def test_work_retry_refuses_a_non_terminal_or_missing_item(tmp_path):
    eng, st, poster, _spy = listener_with_work_item(tmp_path)
    row = st.work_item(INTAKE, "10.0")
    item_id = row["id"]
    # a proposed item (a published branch by definition): refused
    assert st.claim_work_run(item_id, f"hh/work-{item_id}", now=10.0, turn_deadline=99.0)
    assert st.propose_work_item(item_id, pr=7, candidate_sha=SHA, now=11.0)
    assert eng.handle_envelope("EP", dm_event(text=f"ход заново {item_id}")) == "work-item-retry"
    assert st.work_item(INTAKE, "10.0")["state"] == "proposed"
    assert "нельзя запустить заново" in poster.posts[-1][2]
    # an unknown id: refused with the clear text
    assert eng.handle_envelope("EM", dm_event(text="ход заново 999", ts="2.0")) == "work-item-retry"
    assert "не найден" in poster.posts[-1][2]
    # a duplicate copy of the same command: ignored as a duplicate
    assert eng.handle_envelope("EP", dm_event(text=f"ход заново {item_id}",
                                              ts="3.0")) == "duplicate"


def test_a_refused_scope_item_can_be_restarted_by_hand(tmp_path):
    # the slice-3 refusal is terminal for the machine, `ход заново` is the
    # owner's way to have another focused attempt (no PR was published)
    eng, st, _poster, _spy = listener_with_work_item(tmp_path)
    row = st.work_item(INTAKE, "10.0")
    item_id = row["id"]
    assert st.claim_work_run(item_id, f"hh/work-{item_id}", now=10.0, turn_deadline=99.0)
    assert st.refuse_work_item(item_id, reason="scope-path", now=11.0)
    assert eng.handle_envelope("ER", dm_event(text=f"ход заново {item_id}")) == "work-item-retry"
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["attempts"], fresh["reason"]) == ("queued", 0, None)


def test_forbidden_scope_path_blocks_systemd_path_compose_locks_deploy_alembic():
    # review round 1, finding 1
    for path in (
        "orchestration/systemd-user/claude-plugins-mode.path",
        "compose.yaml",
        "compose.override.yml",
        "pnpm-lock.yaml",
        "yarn.lock",
        "Cargo.lock",
        "deploy.sh",
        "alembic.ini",
    ):
        assert workrun.forbidden_scope_path(path) is True, path


def test_added_patch_lines_keeps_plus_plus_plus_content_line():
    # review round 1, finding 2: `++ contact@example.org` renders as `+++ contact@example.org`
    raw_hunk = b"diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1,0 +1,1 @@\n+++ contact@example.org\n"
    extracted = workrun.added_patch_lines(raw_hunk)
    assert "contact@example.org" in extracted
    assert "b/a.txt" not in extracted
    assert workrun.scope_pii_found(extracted) is True
    assert workrun.scope_pii_found(workrun.added_patch_lines(b"+++ contact@example.org")) is True


def test_verify_scope_refuses_merge_commit_on_built_sha(tmp_path, monkeypatch):
    # review round 1, finding 3
    side, _handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    git("checkout", "-q", "-b", "side", base, cwd=str(worker))
    (worker / "side.txt").write_text("side\n", encoding="utf-8")
    worker_commit(git, worker, "side")
    git("checkout", "-q", "hh/work-1", cwd=str(worker))
    (worker / "main2.txt").write_text("main2\n", encoding="utf-8")
    worker_commit(git, worker, "main2")
    git("-c", "user.email=worker@demo.invalid", "-c", "user.name=worker",
        "merge", "--no-ff", "side", "-qm", "merge", cwd=str(worker))
    merge_sha = git("rev-parse", "HEAD", cwd=str(worker)).stdout.decode().strip()
    priv = side._private("example/demo")
    git("fetch", "-q", str(worker), f"{merge_sha}:refs/heads/hh/work-1", cwd=str(priv))
    assert side.verify_scope("example/demo", merge_sha) == "scope-commits"


def test_scope_gate_refuses_empty_commit_diff(tmp_path, monkeypatch):
    # review round 1, note 6
    side, _handoff, base, worker, git = real_git_harness(tmp_path, monkeypatch)
    git("-c", "user.email=worker@demo.invalid", "-c", "user.name=worker",
        "commit", "--allow-empty", "-qm", "empty", cwd=str(worker))
    tip = git("rev-parse", "HEAD", cwd=str(worker)).stdout.decode().strip()
    assert side._scope_gate(worker, base, tip) == "scope-commits"


def test_work_retry_atomic_when_sqlite_locked_keeps_inbox_and_applies_on_retry(tmp_path, monkeypatch):
    # review round 1, finding 4
    import sqlite3

    eng, st, _poster, _spy = listener_with_work_item(tmp_path)
    st.claim_work_run(1, "hh/work-1", now=10.0, turn_deadline=99.0)
    st.refuse_work_item(1, reason="scope-path", now=11.0)
    ev = dm_event(text="ход заново 1")
    st.inbox_put("ERETRY", ev)
    orig = st.apply_work_item_retry
    calls = [0]

    def flaky(*a, **k):
        calls[0] += 1
        if calls[0] == 1:
            raise sqlite3.OperationalError("database is locked")
        return orig(*a, **k)

    monkeypatch.setattr(st, "apply_work_item_retry", flaky)
    assert eng.process_one() == ("ERETRY", "retrying")
    assert st.inbox_count() == 1
    assert st.work_item_by_id(1)["state"] == "refused"
    assert eng.process_one() == ("ERETRY", "work-item-retry")
    assert st.inbox_count() == 0
    assert st.work_item_by_id(1)["state"] == "queued"


def test_work_start_atomic_resets_breaker_streak_or_keeps_inbox_on_lock(tmp_path, monkeypatch):
    # review round 1, finding 5
    import sqlite3

    eng, st, _poster, _spy = listener_with_work_item(tmp_path)
    st.set_work_runs_stopped(True, user_id="breaker", now=1.0)
    st.set_watch_meta(workrun.BREAKER_STREAK_KEY, 3.0)
    ev = dm_event(text="ходы пуск")
    st.inbox_put("ESTART", ev)
    orig = st.apply_work_runs_control
    calls = [0]

    def flaky(*a, **k):
        calls[0] += 1
        if calls[0] == 1:
            raise sqlite3.OperationalError("database is locked")
        return orig(*a, **k)

    monkeypatch.setattr(st, "apply_work_runs_control", flaky)
    assert eng.process_one() == ("ESTART", "retrying")
    assert st.inbox_count() == 1
    assert st.work_runs_stopped() is True
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 3.0
    assert eng.process_one() == ("ESTART", "work-runs-control")
    assert st.inbox_count() == 0
    assert st.work_runs_stopped() is False
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 0.0


def test_forbidden_scope_path_blocks_systemd_slice_and_installers():
    # review round 2, finding 1
    assert workrun.forbidden_scope_path("orchestration/systemd-user/hw-run-jobs.slice") is True
    assert workrun.forbidden_scope_path("orchestration/systemd-user/example.sh") is True


def test_added_patch_lines_preserves_cr_separated_csv_email():
    # review round 2, finding 2
    raw = (
        b"diff --git a/a.csv b/a.csv\n"
        b"new file mode 100644\n"
        b"index 0000000..1111111\n"
        b"--- /dev/null\n"
        b"+++ b/a.csv\n"
        b"@@ -0,0 +1 @@\n"
        b"+name,email\rAlice,contact@example.org\r\n"
    )
    extracted = workrun.added_patch_lines(raw)
    assert "contact@example.org" in extracted
    assert workrun.scope_pii_found(extracted) is True


def test_breaker_failure_is_atomic_when_watch_meta_locked(tmp_path):
    # review round 2, finding 3: a locked watch_meta must roll back fail_work_item
    # so the slot stays working and a 4th item cannot be claimed.
    import sqlite3

    _, st = admit_n(tmp_path, 4)
    d, _, _, _ = breaker_dispatcher(tmp_path, st, ScriptedGit([]))
    st.set_watch_meta(workrun.BREAKER_STREAK_KEY, 2.0)
    assert st.claim_work_run(3, "hh/work-3", now=10.0, turn_deadline=99.0) is True
    # Hold a read lock on watch_meta from a second connection on the same db?
    # Better: in-memory test via a second Store or monkeypatching _db?
    # Use a second sqlite3 connection to tmp_path/state.db holding an IMMEDIATE lock!
    other = sqlite3.connect(tmp_path / "state.db", timeout=0.05)
    other.execute("BEGIN IMMEDIATE")
    st._db.execute("PRAGMA busy_timeout = 50")
    try:
        try:
            d._fail(st.work_item_by_id(3), "deadline")
            assert False, "expected OperationalError"
        except sqlite3.OperationalError:
            pass
    finally:
        other.rollback()
        other.close()
    assert st.work_item_by_id(3)["state"] == "working"
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 2.0
    assert st.claim_work_run(4, "hh/work-4", now=20.0, turn_deadline=99.0) is False
    # Once unlocked, retry succeeds and trips the breaker atomically.
    d._fail(st.work_item_by_id(3), "deadline")
    assert st.work_item_by_id(3)["state"] == "failed"
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 3.0
    assert st.work_runs_stopped() is True


def test_expire_deadline_trips_breaker_on_third_system_failure(tmp_path):
    # review round 3, finding 1
    _, st = admit_n(tmp_path, 3)
    d, _, _, _ = breaker_dispatcher(tmp_path, st, ScriptedGit([]))
    st.set_watch_meta(workrun.BREAKER_STREAK_KEY, 2.0)
    assert st.claim_work_run(3, "hh/work-3", now=1.0, turn_deadline=99.0) is True
    d._kill_expired_worker = lambda: None
    assert d._expire(st.work_item_by_id(3)) is True
    assert st.work_item_by_id(3)["reason"] == "deadline"
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 3.0
    assert st.work_runs_stopped() is True


def test_propose_resets_breaker_atomically_with_watch_meta_lock(tmp_path):
    # review round 3, finding 2
    import sqlite3

    _, st = admit_n(tmp_path, 3)
    d, _, _, _ = breaker_dispatcher(tmp_path, st, ScriptedGit([]))
    st.set_watch_meta(workrun.BREAKER_STREAK_KEY, 2.0)
    assert st.claim_work_run(1, "hh/work-1", now=1.0, turn_deadline=99.0) is True
    other = sqlite3.connect(tmp_path / "state.db", timeout=0.05)
    other.execute("BEGIN IMMEDIATE")
    st._db.execute("PRAGMA busy_timeout = 50")
    try:
        try:
            d._propose(st.work_item_by_id(1), (1, SHA))
            assert False, "expected OperationalError"
        except sqlite3.OperationalError:
            pass
    finally:
        other.rollback()
        other.close()
    assert st.work_item_by_id(1)["state"] == "working"
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 2.0
    d._propose(st.work_item_by_id(1), (1, SHA))
    assert st.work_item_by_id(1)["state"] == "proposed"
    assert st.watch_meta_value(workrun.BREAKER_STREAK_KEY) == 0.0


def test_open_prs_state_passes_limit_100(tmp_path):
    # review round 3, note 3
    _, st = admit_n(tmp_path, 1)
    gh = TicketPrGh()
    d, _, _ = make_dispatcher(tmp_path, st=st, gh=gh)
    assert d._open_prs_state(st.work_item_by_id(1)) == "ok"
    assert "--limit" in gh.pr_list_calls[0] and "100" in gh.pr_list_calls[0]


def test_work_retry_second_refusal_is_not_dropped_from_owner_digest(tmp_path):
    # review round 4, finding 1
    eng, st, _poster, _spy = listener_with_work_item(tmp_path)
    d, _, _ = make_dispatcher(tmp_path, st=st)
    assert st.claim_work_run(1, "hh/work-1", now=1.0, turn_deadline=99.0) is True
    d._refuse_scope(st.work_item_by_id(1), "scope-path")
    st.watch_mark_digested([(INTAKE, "10.0-refused")], now=2.0)
    assert eng.handle_envelope("R", dm_event(text="ход заново 1")) == "work-item-retry"
    assert st.claim_work_run(1, "hh/work-1", now=3.0, turn_deadline=99.0) is True
    d._refuse_scope(st.work_item_by_id(1), "scope-size")
    undigested = st.watch_queue_items(undigested=True)
    assert len(undigested) == 1
    assert undigested[0]["ts"] == "10.0-refused-r1"
    assert "scope-size" in undigested[0]["summary"]
