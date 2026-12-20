"""workrun round 4: FINDINGS_R3 «Required fixes» (candidate 467c1c3d).

1. The session id is uuid5(fixed namespace, "hh-work-<id>-<attempt>") — a
   REAL UUID the claude binary accepts (the round-3 day-string was not).
2. Worker processes are killed ONLY after the preflight PASSED for that
   exact uid in this process lifetime, with uid ≠ listener re-checked
   right before the kill — a refused/same-uid preflight means stop() and
   the deadline never call kill.
3. The worker-uid view is a strict tri-state: alive/none/unknown; any
   launch error, timeout or UNEXPECTED OUTPUT (exit 0 without pids, exit 1
   with pids, stderr noise) is unknown; unknown or kill-not-verified → no
   import, no publish; past the deadline → `failed` + ONE owner message.
4. Hand-off reads are fail-closed: O_NOFOLLOW|O_NONBLOCK, fstat must be a
   regular file owned by the worker uid, size ≤ cap on stat AND on the
   read; parent dirs are real dirs, never symlinks; the `sudo cat`
   fallback is GONE.
5. The import demands `git bundle list-heads` with EXACTLY one ref
   `refs/heads/hh/work-<id>` (no tags), a verify prerequisite exactly
   equal to the base SHA, then a fsck'd `--no-tags` fetch into a
   throw-away QUARANTINE with count-objects caps, and only then the
   validated range into the private clone; any failure → quarantine
   deleted, item failed.
6. The row deadline is absolute: past it, a PR-read error or an unknown
   uid status can no longer hold the single slot.
7. The validated SHA is persisted as `built_sha` at the `built` marker;
   every publish retry pushes exactly `built_sha` and never reads out/.

Only boundaries are faked (runners, launchers, gh, Slack); the real
BundleGitSide, Preflight and the store run against a real filesystem.
"""
import os
import shutil
import uuid
from pathlib import Path

import pytest

from tests.test_hh_listener import FakePoster
from tests.test_hh_ticket import FakeGh, INTAKE, REPO, admitted_store, create
from tests.test_hh_workrun import (
    SHA, FailPreflight, FakeBundleGit, FakeWorkGh, fake_worker_user,
    make_dispatcher,
)
from tests.test_hh_workrun_r3 import ScriptedRunner, UidLauncher, fake_bundle, git_script, seed_handoff
from tools.hh import workrun

TIP = SHA  # the FakeWorkGh PR head is this sha; candidate == built line up
BASE = "d" * 40
OTHER = "e" * 40
BRANCH = "hh/work-1"


def ok(stdout=b""):
    return {"exit": 0, "stdout": stdout, "stderr": b"", "timeout": False}


# --- fix 1: the session id is a real uuid5 of item and attempt ---------------


def test_session_id_is_a_real_uuid5_of_item_and_attempt():
    sid = workrun.work_session_id(3, 2)
    assert str(uuid.UUID(sid)) == sid              # the REAL parser accepts it
    assert sid == str(uuid.uuid5(workrun.WORK_SESSION_NAMESPACE, "hh-work-3-2"))
    assert workrun.work_session_id(3, 2) == sid    # deterministic
    assert workrun.work_session_id(3, 3) != sid    # the attempt is part of it
    assert workrun.work_session_id(4, 2) != sid    # the item is part of it


def test_the_launched_turn_uses_the_uuid_session_id(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = UidLauncher()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               gh=FakeWorkGh(prs=[]), git=FakeBundleGit(tip=TIP))
    assert dispatcher.run_once() is True
    (call,) = launcher.calls
    argv = call["argv"]
    sid = argv[argv.index("--session-id") + 1]
    assert str(uuid.UUID(sid)) == sid              # the real parser accepts it
    assert sid == workrun.work_session_id(st.work_item(INTAKE, "10.0")["id"], 1)


# --- fix 2: kills only after a PASSED preflight, uid re-checked --------------


def test_stop_never_kills_after_a_refused_preflight(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = UidLauncher(alive="alive")
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               preflight=FailPreflight())
    assert dispatcher.run_once() is True           # the isolation branch: no launch
    assert launcher.calls == []
    dispatcher.stop(timeout=5.0)
    assert launcher.kill_calls == []               # never kill on a refused preflight


def test_no_kill_when_the_worker_user_is_the_listeners_uid(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, uid=os.getuid())   # the BLOCKER scenario
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = UidLauncher(alive="alive")
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher)
    dispatcher.stop(timeout=5.0)
    assert dispatcher._kill_worker_processes("hh-worker") is False
    assert launcher.kill_calls == []


def test_kill_rechecks_the_uid_right_before_the_kill(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = UidLauncher()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               gh=FakeWorkGh(prs=[]))
    assert dispatcher.run_once() is True           # the preflight passed this lifetime
    fake_worker_user(monkeypatch, uid=os.getuid())  # repointed to the listener's uid
    assert dispatcher._kill_worker_processes("hh-worker") is False
    assert launcher.kill_calls == []


def test_stop_does_not_kill_a_different_uid_with_the_same_name(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, uid=os.getuid() + 100)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = UidLauncher()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher)
    assert dispatcher.run_once() is True
    launcher.alive = "alive"
    fake_worker_user(monkeypatch, uid=os.getuid() + 101)
    dispatcher.stop()
    assert not launcher.kill_calls


# --- fix 3: strict tri-state; unknown past the deadline fails loudly ----------


def test_worker_alive_is_unknown_on_unexpected_output():
    cases = (
        ({"exit": 0, "stdout": b"12\n34\n", "stderr": b""}, "alive"),
        ({"exit": 0, "stdout": b"", "stderr": b""}, "unknown"),      # no pids
        ({"exit": 0, "stdout": b"junk\n", "stderr": b""}, "unknown"),
        ({"exit": 0, "stdout": b"12\n", "stderr": b"noise"}, "unknown"),
        ({"exit": 1, "stdout": b"", "stderr": b""}, "none"),
        ({"exit": 1, "stdout": b"\n", "stderr": b""}, "unknown"),
        ({"exit": 1, "stdout": b"12\n", "stderr": b""}, "unknown"),  # pids on exit 1
        ({"exit": 2, "stdout": b"", "stderr": b"pgrep: no"}, "unknown"),
        ({"exit": 124, "stdout": b"", "stderr": b"", "timeout": True}, "unknown"),
        ({"exit": 1, "stdout": b"", "stderr": b"", "launch_error": True}, "unknown"),
    )
    for served, want in cases:
        class One:
            def run(self, argv, *, timeout, cancel=None, env=None):
                return served
        assert workrun.SudoWorkerLauncher(runner=One()).worker_alive("hh-worker") == want


def test_pgrep_launch_failure_is_unknown(monkeypatch):
    def unavailable(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(workrun.subprocess, "Popen", unavailable)
    launcher = workrun.SudoWorkerLauncher(workrun.CommandRunner())
    assert launcher.worker_alive("hh-worker") == "unknown"


def test_failed_kill_is_not_verified():
    def answer(argv):
        if argv[0] == "pgrep":
            return ok(b"12\n")
        return {"exit": 1, "stdout": b"", "stderr": b"denied"}

    launcher = workrun.SudoWorkerLauncher(ScriptedRunner(answer))
    assert launcher.kill_worker(os.getuid() + 42) is False


def test_unverified_kill_holds_the_slot_without_import_or_publish(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = UidLauncher(alive_after_turn="unknown", kill_ok=False)
    git, gh = FakeBundleGit(), FakeWorkGh()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, git=git, gh=gh)
    assert dispatcher.run_once() is True
    dispatcher.reconcile()
    assert st.work_item(INTAKE, "10.0")["state"] == "working"
    assert [call[0] for call in git.calls] == ["prepare"]
    assert not gh.create_pr_calls


def test_unknown_uid_status_past_the_deadline_fails_with_one_owner_message(
        tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    item_id = st.work_item(INTAKE, "10.0")["id"]
    assert st.claim_work_run(item_id, BRANCH, now=1.0, turn_deadline=2.0) is True
    launcher, git = UidLauncher(alive="unknown", kill_ok=False), FakeBundleGit(tip=TIP)
    poster = FakePoster()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               gh=FakeWorkGh(), git=git, poster=poster,
                                               now=lambda: 100.0)
    dispatcher.reconcile()
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("failed", "deadline")
    assert git.calls == []                          # no import, no publish
    assert len(poster.posts) == 1
    assert workrun.STAFF_FAILURE_TEXT in poster.posts[0][2]
    assert poster.private == []  # the failed result rides the owner digest, no DM
    (digest,) = [i for i in st.watch_queue_items() if i["ts"] == "10.0-failed"]
    assert (digest["route"], digest["urgency"]) == ("owner", "today")
    assert "не получился" in digest["summary"]


def test_kill_not_verified_past_the_deadline_fails_with_one_owner_message(
        tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    item_id = st.work_item(INTAKE, "10.0")["id"]
    assert st.claim_work_run(item_id, BRANCH, now=1.0, turn_deadline=2.0) is True
    launcher, git = UidLauncher(alive="alive", kill_ok=False), FakeBundleGit(tip=TIP)
    poster = FakePoster()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               gh=FakeWorkGh(), git=git, poster=poster,
                                               now=lambda: 100.0)
    dispatcher.reconcile()
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("failed", "deadline")
    assert git.calls == []                          # never judged on an unkillable uid
    assert len(poster.posts) == 1
    # before the deadline the same shape still WAITS (never a rerun)
    st.enqueue_work_item(INTAKE, "11.0", REPO, 5, "safe", now=2.0)
    second = st.work_item(INTAKE, "11.0")
    assert st.claim_work_run(second["id"], "hh/work-2", now=1.0,
                             turn_deadline=10_000.0) is True
    dispatcher2, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                                gh=FakeWorkGh(), git=git,
                                                now=lambda: 5000.0)
    dispatcher2.reconcile()
    assert st.work_item(INTAKE, "11.0")["state"] == "working"


# --- fix 4: fail-closed hand-off reads, no sudo cat fallback -----------------


@pytest.fixture(autouse=True)
def fictional_bundle_owner(monkeypatch):
    fake_worker_user(monkeypatch, uid=os.getuid())


def make_real_git(tmp_path, script):
    runner = ScriptedRunner(script)
    return workrun.BundleGitSide(runner=runner, root=tmp_path / "workruns"), runner


def serve_git(*, counters=b"count: 0\nsize: 0\nin-pack: 12\nsize-pack: 8\n",
              counters_after=None, **overrides):
    """Return the two quarantine measurements around the bundle fetch."""
    counts = iter((counters, counters if counters_after is None else counters_after))
    return git_script(**{"count-objects": lambda: ok(next(counts)), **overrides})


def test_symlinked_bundle_is_refused(tmp_path):
    git, _runner = make_real_git(tmp_path, serve_git())
    handoff = seed_handoff(git, "example/demo", 1)
    real = handoff / "out" / "real.bundle"
    real.write_bytes(b"PACK-fake-bundle")
    (handoff / "out" / "1" / "work.bundle").unlink()
    (handoff / "out" / "1" / "work.bundle").symlink_to(real)
    assert git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1) == (None, "bundle-unreadable")


def test_fifo_bundle_is_refused_without_blocking(tmp_path):
    git, _runner = make_real_git(tmp_path, serve_git())
    handoff = seed_handoff(git, "example/demo", 1)
    (handoff / "out" / "1" / "work.bundle").unlink()
    os.mkfifo(handoff / "out" / "1" / "work.bundle")
    assert git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1) == (None, "bundle-unreadable")


def test_symlinked_parent_dirs_are_refused(tmp_path):
    git, _runner = make_real_git(tmp_path, serve_git())
    handoff = seed_handoff(git, "example/demo", 1)
    real_out = handoff / "out-real"
    (real_out / "1").mkdir(parents=True)
    (real_out / "1" / "work.bundle").write_bytes(b"PACK-fake-bundle")
    shutil.rmtree(handoff / "out")
    (handoff / "out").symlink_to(real_out)
    assert git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1) == (None, "bundle-unreadable")


def test_foreign_owned_bundle_is_refused(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, uid=os.getuid() + 4242)  # the file is OURS
    git, _runner = make_real_git(tmp_path, serve_git())
    seed_handoff(git, "example/demo", 1)
    tip, detail = git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1)
    assert (tip, detail) == (None, "bundle-owner")


def test_worker_owned_bundle_is_accepted(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, uid=os.getuid())          # we ARE the owner
    git, runner = make_real_git(tmp_path, serve_git())
    seed_handoff(git, "example/demo", 1)
    assert git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1) == (TIP, None)


def test_unreadable_bundle_has_no_sudo_cat_fallback(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, uid=os.getuid())
    git, runner = make_real_git(tmp_path, serve_git())
    handoff = seed_handoff(git, "example/demo", 1)
    (handoff / "out" / "1" / "work.bundle").chmod(0o000)
    tip, detail = git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1)
    assert (tip, detail) == (None, "bundle-unreadable")
    assert all("sudo" not in c["argv"][:1] for c in runner.calls)   # no fallback, ever


# --- fix 5: one ref, prerequisite == base, quarantine, caps ------------------


def quarantine_dirs(tmp_path):
    return list((tmp_path / "workruns" / "private").glob("quar-*"))


def test_import_flows_through_the_quarantine_with_fsck_and_caps(tmp_path):
    git, runner = make_real_git(tmp_path, serve_git())
    seed_handoff(git, "example/demo", 1)
    tip, detail = git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1)
    assert (tip, detail) == (TIP, None)
    private = tmp_path / "workruns" / "private" / "example__demo.git"
    # exactly one ref, and it is THE branch (no tags, no extra refs)
    (heads,) = [c for c in runner.calls if "list-heads" in c["argv"]]
    assert heads["argv"][-1].endswith("import-1.bundle")
    # the bundle fetch into the QUARANTINE: fsck on, --no-tags, exact refspec
    quar_fetches = [c for c in runner.calls
                    if "fetch" in c["argv"] and "quar-" in c["argv"][c["argv"].index("-C") + 1]
                    and any(part.endswith("import-1.bundle") for part in c["argv"])]
    assert len(quar_fetches) == 1, [c["argv"] for c in runner.calls]
    argv = quar_fetches[0]["argv"]
    assert "--no-tags" in argv
    assert "fetch.fsckObjects=true" in argv and "transfer.fsckObjects=true" in argv
    assert argv[-1] == f"+refs/heads/{BRANCH}:refs/heads/quar"
    # the object/size caps were measured with count-objects in the quarantine
    counts = [c for c in runner.calls if "count-objects" in c["argv"]]
    assert len(counts) == 2                       # before and after the bundle fetch
    assert all("quar-" in c["argv"][c["argv"].index("-C") + 1] for c in counts)
    # only the validated range is copied into the PRIVATE clone, by tip sha
    priv_fetches = [c for c in runner.calls
                    if "fetch" in c["argv"]
                    and c["argv"][c["argv"].index("-C") + 1] == str(private)]
    (imp,) = [c for c in priv_fetches if c["argv"][-1] == f"+{TIP}:refs/hh/import/1"]
    assert any("quar-" in part for part in imp["argv"])        # source is the quarantine
    assert "--no-tags" in imp["argv"]
    # the quarantine is GONE afterwards, and no git call touched out/
    assert quarantine_dirs(tmp_path) == []
    for call in runner.calls:
        joined = " ".join(call["argv"])
        assert "/out/" not in joined, call["argv"]


@pytest.mark.parametrize("heads,want", [
    (f"{TIP} refs/heads/{BRANCH}\n{OTHER} refs/tags/v1\n", "bundle-heads"),
    (f"{OTHER} refs/heads/other\n", "bundle-heads"),
    (f"{TIP} refs/heads/{BRANCH}\n{OTHER} refs/heads/{BRANCH}\n", "bundle-heads"),
    ("", "bundle-heads"),
])
def test_list_heads_must_list_exactly_the_work_branch(tmp_path, heads, want):
    git, _runner = make_real_git(tmp_path, serve_git(**{"list-heads": ok(heads.encode())}))
    seed_handoff(git, "example/demo", 1)
    assert git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1) == (None, want)


@pytest.mark.parametrize("prerequisites", [(), (OTHER,), (BASE, OTHER)])
def test_prerequisite_must_equal_the_base_exactly(tmp_path, prerequisites):
    git, runner = make_real_git(tmp_path, serve_git())
    seed_handoff(git, REPO, 1, bundle=fake_bundle(prerequisites=prerequisites))
    assert git.import_branch(REPO, 1, BRANCH, worker_user="hh-worker", attempt=1) == (None, "bundle-prereq")
    assert not runner.with_word("fetch")


def test_quarantine_object_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(workrun, "MAX_QUARANTINE_OBJECTS", 10)
    git, _runner = make_real_git(tmp_path, serve_git(
        counters_after=b"count: 0\nsize: 0\nin-pack: 999\nsize-pack: 8\n"))
    seed_handoff(git, "example/demo", 1)
    assert git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1) == (None, "quarantine-objects")
    assert quarantine_dirs(tmp_path) == []       # deleted on failure too


def test_quarantine_size_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(workrun, "MAX_QUARANTINE_KIB", 4)
    git, _runner = make_real_git(tmp_path, serve_git(
        counters_after=b"count: 0\nsize: 0\nin-pack: 12\nsize-pack: 99\n"))
    seed_handoff(git, "example/demo", 1)
    assert git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1) == (None, "quarantine-objects")


def test_quarantine_checks_expanded_object_size_not_only_pack_size(tmp_path, monkeypatch):
    monkeypatch.setattr(workrun, "MAX_QUARANTINE_KIB", 16)
    sizes = iter((b"50\n", b"50\n20000\n"))
    git, runner = make_real_git(tmp_path, serve_git(**{"cat-file": lambda: ok(next(sizes))}))
    seed_handoff(git, REPO, 1)
    assert git.import_branch(REPO, 1, BRANCH, worker_user="hh-worker", attempt=1) == (None, "quarantine-objects")
    assert not any(f"+{TIP}:refs/hh/import/1" in c["argv"] for c in runner.calls)
    assert not quarantine_dirs(tmp_path)


def test_quarantine_fetch_failure_deletes_the_quarantine(tmp_path):
    git, _runner = make_real_git(tmp_path, serve_git())
    seed_handoff(git, "example/demo", 1)
    # make ONLY the fsck'd bundle fetch fail
    original = git._runner.script

    def selective(argv):
        if any("fsckObjects" in part for part in argv):
            return {"exit": 128, "stdout": b"", "stderr": b"no", "timeout": False}
        return original(argv)

    git._runner.script = selective
    assert git.import_branch("example/demo", 1, BRANCH, worker_user="hh-worker", attempt=1) == (None, "quarantine-fetch")
    assert quarantine_dirs(tmp_path) == []


# --- fix 6: the deadline is absolute -----------------------------------------

def test_pr_read_error_cannot_hold_the_slot_past_the_deadline(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    item_id = st.work_item(INTAKE, "10.0")["id"]
    assert st.claim_work_run(item_id, BRANCH, now=1.0, turn_deadline=2.0) is True
    launcher, git = UidLauncher(alive="unknown", kill_ok=False), FakeBundleGit(tip=TIP)
    poster = FakePoster()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               gh=FakeWorkGh(fail_pr=True), git=git,
                                               poster=poster, now=lambda: 100.0)
    dispatcher.reconcile()
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("failed", "deadline")
    assert len(poster.posts) == 1
    # the slot is FREE: a second queued item is claimable again
    st.enqueue_work_item(INTAKE, "11.0", REPO, 5, "safe", now=2.0)
    assert st.claim_work_run(st.work_item(INTAKE, "11.0")["id"], "hh/work-2",
                             now=100.0, turn_deadline=200.0) is True


def test_deadline_wins_even_if_a_pr_exists(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    assert st.claim_work_run(1, BRANCH, now=1.0, turn_deadline=2.0)
    gh = FakeWorkGh(prs=[{"number": 7, "headRefOid": TIP}])
    git = FakeBundleGit()
    dispatcher, _, poster = make_dispatcher(tmp_path, st=st, gh=gh, git=git, now=lambda: 2.0)
    dispatcher.reconcile()
    dispatcher.reconcile()
    row = st.work_item_by_id(1)
    assert (row["state"], row["reason"]) == ("failed", "deadline")
    assert not git.calls
    assert len(poster.posts) == 1


def test_deadline_crossed_during_pr_lookup_fails_before_proposing(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    assert st.claim_work_run(1, BRANCH, now=1.0, turn_deadline=10.0)
    now = 2.0

    class SlowGh(FakeWorkGh):
        def run(self, argv):
            nonlocal now
            now = 10.0
            return super().run(argv)

    gh = SlowGh(prs=[{"number": 7, "headRefOid": TIP}])
    dispatcher, _, poster = make_dispatcher(tmp_path, st=st, gh=gh, now=lambda: now)
    dispatcher.reconcile()
    assert st.work_item_by_id(1)["reason"] == "deadline"
    assert len(poster.posts) == 1


# --- fix 7: built_sha is persisted and every retry pushes exactly it ----------


def test_rejected_quarantine_is_terminal_without_a_publish(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    git = FakeBundleGit(import_detail="quarantine-objects")
    gh = FakeWorkGh()
    dispatcher, _, poster = make_dispatcher(tmp_path, st=st, git=git, gh=gh)
    assert dispatcher.run_once() is True
    row = st.work_item_by_id(1)
    assert (row["state"], row["reason"], row["attempts"]) == ("failed", "quarantine-objects", 1)
    assert not gh.create_pr_calls and len(poster.posts) == 1


def test_legacy_built_row_without_a_persisted_sha_never_reimports(tmp_path):
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    assert st.claim_work_run(1, BRANCH, now=1.0, turn_deadline=3000.0)
    st._db.execute("UPDATE work_items SET built_at = 2 WHERE id = 1")
    st._db.commit()
    git = FakeBundleGit(tip=OTHER)
    dispatcher, _, poster = make_dispatcher(tmp_path, st=st, git=git)
    dispatcher.reconcile()
    assert (st.work_item_by_id(1)["state"], git.calls) == ("failed", [])
    assert len(poster.posts) == 1

def test_built_sha_is_persisted_and_retries_push_it_without_rereading_out(
        tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    item_id = st.work_item(INTAKE, "10.0")["id"]
    branch = f"hh/work-{item_id}"
    first = FakeBundleGit(tip=TIP, push_ok=False)
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=UidLauncher(),
                                               gh=FakeWorkGh(prs=[]), git=first,
                                               now=lambda: 100.0)
    assert dispatcher.run_once() is True          # the turn ran; the push deferred
    row = st.work_item(INTAKE, "10.0")
    assert row["built_at"] is not None
    assert row["built_sha"] == TIP                # the validated SHA is persisted
    # the worker REWRITES out/work.bundle between the retries: irrelevant now
    forged = FakeBundleGit(tip=OTHER, push_ok=True)
    dispatcher._git = forged
    for _ in range(workrun.MAX_PUBLISH_ATTEMPTS):
        dispatcher.reconcile()
    final = st.work_item(INTAKE, "10.0")
    assert final["state"] == "proposed"
    assert (final["candidate_sha"], final["built_sha"]) == (TIP, TIP)
    imports = [c for c in forged.calls if c[0] == "import"]
    assert imports == []                          # out/ is never read again
    (push,) = [c for c in forged.calls if c[0] == "push"]
    assert push == ("push", REPO, item_id, TIP, branch)   # exactly built_sha
