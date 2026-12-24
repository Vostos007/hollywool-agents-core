"""Retry cleanup is bounded, scoped to the item, and runs under the worker UID."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import shutil
from pathlib import Path


import pytest

from tests.test_hh_sayd import FakePoster as DmPoster
from tests.test_hh_ticket import REPO, FakeGh
from tests.test_hh_workrun import (
    FailPreflight,
    FakeLauncher,
    admitted_two,
    fake_worker_user,
    make_dispatcher,
    ticket_for,
)
from tests.test_hh_workrun_r3 import git_script, make_real_git, ok
from tools.hh import workrun

class _Box:
    """Coordinator-inbox test double: records (key, title, body)."""

    def __init__(self, sink):
        self._sink = sink

    def submit(self, key, title, body):
        self._sink.append((key, title, list(body)))
        return True



@pytest.mark.parametrize("cleanup_ok", [False, True], ids=["denied", "removed"])
def test_worker_owned_output_does_not_stall_queue(tmp_path, monkeypatch, cleanup_ok):
    fake_worker_user(monkeypatch)
    st = admitted_two(tmp_path)
    github = FakeGh()  # one GitHub: every issue has its own number
    for turn, ts in (("T1", "10.0"), ("T2", "11.0")):
        assert ticket_for(st, github, turn, ts)["ok"]
    git, runner = make_real_git(tmp_path)
    handoff = Path(git.handoff_path(REPO, 1))
    locked = handoff / "out" / "1" / "locked"
    launcher = FakeLauncher(result={"exit": 1})
    dispatcher, _, poster = make_dispatcher(tmp_path, st=st, launcher=launcher, git=git)
    assert dispatcher.run_once()
    locked.mkdir()
    local_rmtree = shutil.rmtree

    def deny_local_cleanup(path, *args, **kwargs):
        if Path(path) == handoff and locked.exists():
            raise PermissionError("fictional filesystem refusal")
        return local_rmtree(path, *args, **kwargs)

    git_run = git_script()

    def run(argv):
        if "/bin/rm" not in argv:
            return git_run(argv)
        target = Path(argv[-1])
        assert argv == ["sudo", "-n", "-u", "hh-worker", "/bin/rm", "-rf", "--", str(target)]
        assert target == handoff.with_name(".cleanup-item-1") / "out"
        assert target.is_absolute() and not target.is_symlink()
        assert (target / "1" / "locked").is_dir()
        if cleanup_ok:
            local_rmtree(target)
            return ok()
        return {**ok(), "exit": 1}

    monkeypatch.setattr(shutil, "rmtree", deny_local_cleanup)
    runner.script = run

    assert dispatcher.run_once()
    one, two = st.work_item_by_id(1), st.work_item_by_id(2)
    assert (one["state"], one["attempts"], one["reason"]) == (
        "failed", 2, "work-turn" if cleanup_ok else "handoff-cleanup"
    )
    assert len(runner.with_word("/bin/rm")) == 1
    if not cleanup_ok:
        assert two["attempts"] == 1  # already claimed, in the same tick
        assert "item-2" in launcher.calls[-1]["workdir"]
    notices = [text for _, ts, text, fields in poster.posts if ts == "10.0" and not fields]
    assert len(notices) == 1 and f"<@{_HH_OWNER}>" not in notices[0]
    assert "fictional filesystem refusal" not in notices[0]


def test_denied_preflight_never_delegates_cleanup(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_two(tmp_path)
    assert ticket_for(st, FakeGh(), "T1", "10.0")["ok"]
    git, runner = make_real_git(tmp_path)
    git.reset_handoff(1, 1, worker_user="hh-worker")
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, git=git, preflight=FailPreflight())

    dispatcher.run_once()

    assert st.work_item_by_id(1)["reason"] == "isolation-missing"
    assert all(
        call["argv"][0] in (workrun.SETFACL_BIN, workrun.GETFACL_BIN) for call in runner.calls
    )


def test_symlink_output_never_reaches_worker_cleanup(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_two(tmp_path)
    assert ticket_for(st, FakeGh(), "T1", "10.0")["ok"]
    git, runner = make_real_git(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = outside / "kept"
    protected.touch()
    handoff = Path(git.handoff_path(REPO, 1))
    discard = handoff.with_name(".cleanup-item-1")
    discard.mkdir(parents=True)
    (discard / "out").symlink_to(outside, target_is_directory=True)
    dispatcher, _, poster = make_dispatcher(tmp_path, st=st, git=git)

    assert dispatcher.run_once()
    row = st.work_item_by_id(1)
    assert (row["state"], row["attempts"], row["reason"]) == ("queued", 1, "handoff-cleanup")
    assert not poster.posts
    assert dispatcher.run_once()
    row = st.work_item_by_id(1)
    assert (row["state"], row["attempts"], row["reason"]) == ("failed", 2, "handoff-cleanup")
    assert not runner.calls and protected.exists()
    assert len(poster.posts) == 1


def worker_rm(runner, *, denied=False):
    git_run = git_script()

    def run(argv):
        if "/bin/rm" not in argv:
            return git_run(argv)
        target = Path(argv[-1])
        assert argv == ["sudo", "-n", "-u", "hh-worker", "/bin/rm", "-rf", "--", str(target)]
        assert target.parent.name.startswith(".cleanup-item-") and target.name == "out"
        assert not target.is_symlink()
        if denied:
            return {**ok(), "exit": 1}
        shutil.rmtree(target)
        return ok()

    runner.script = run


def test_terminal_failure_cleans_worker_output_without_another_attempt(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_two(tmp_path)
    assert ticket_for(st, FakeGh(), "T1", "10.0")["ok"]
    git, runner = make_real_git(tmp_path)
    worker_rm(runner)
    handoff = Path(git.handoff_path(REPO, 1))
    local_rmtree = shutil.rmtree

    def deny_listener(path, *args, **kwargs):
        if Path(path) == handoff and (handoff / "out" / "2" / "locked").exists():
            raise PermissionError("fictional filesystem refusal")
        return local_rmtree(path, *args, **kwargs)

    class LeavesOutput(FakeLauncher):
        def run_turn(self, **kwargs):
            (handoff / "out" / str(len(self.calls) + 1) / "locked").mkdir()
            return super().run_turn(**kwargs)

    monkeypatch.setattr(shutil, "rmtree", deny_listener)
    launcher = LeavesOutput(result={"exit": 1})
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, git=git)
    dispatcher.run_once()
    dispatcher.run_once()

    assert st.work_item_by_id(1)["state"] == "failed"
    assert len(launcher.calls) == 2
    assert len(runner.with_word("/bin/rm")) == 2
    assert not handoff.exists() and not handoff.with_name(".cleanup-item-1").exists()


def test_reconcile_sweeps_both_names_but_preserves_live_item(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_two(tmp_path)
    assert ticket_for(st, FakeGh(), "T1", "10.0")["ok"]
    git, runner = make_real_git(tmp_path)
    worker_rm(runner)
    root = Path(git.handoff_path(REPO, 1)).parent
    for name in ("item-1", ".cleanup-item-1", "item-2", ".cleanup-item-2", "unrelated"):
        (root / name / "out" / "1" / "locked").mkdir(parents=True)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, git=git)

    dispatcher.reconcile()

    assert {entry.name for entry in root.iterdir()} == {"item-1", ".cleanup-item-1", "unrelated"}
    assert len(runner.with_word("/bin/rm")) == 2


@pytest.mark.parametrize("verified_uid", [False, True])
def test_stale_cleanup_outage_notifies_once_and_retries(tmp_path, monkeypatch, verified_uid):
    fake_worker_user(monkeypatch)
    git, runner = make_real_git(tmp_path)
    worker_rm(runner, denied=True)
    root = Path(git.handoff_path(REPO, 1)).parent
    for item_id in (1, 2):
        (root / f".cleanup-item-{item_id}" / "out" / "1" / "locked").mkdir(parents=True)
    poster = DmPoster()
    notices = []
    dispatcher, st, _ = make_dispatcher(tmp_path, git=git, poster=poster,
                                       preflight=None if verified_uid else FailPreflight(),
                                       inbox=_Box(notices))

    dispatcher.reconcile()
    dispatcher.run_once()

    assert len(runner.with_word("/bin/rm")) == (4 if verified_uid else 0)
    assert len(list(root.iterdir())) == 2
    # 17.12.2026: the cleanup-outage notice goes to the coordinator inbox,
    # never a DM to the owner.
    assert poster.posts == [] and poster.dms == []
    assert len(notices) == 1 and "остались файлы фоновой работы: 2" in notices[0][2][0]

    worker_rm(runner)
    recovered, _, _ = make_dispatcher(tmp_path, st=st, git=git, poster=poster,
                                      inbox=_Box(notices))
    recovered.run_once()
    assert not list(root.iterdir())
    assert len(notices) == 1
