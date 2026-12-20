"""Round 6 regressions at the dispatcher's worker-data boundary."""
import os
import stat
from pathlib import Path

import pytest

from tests.test_hh_ticket import REPO, FakeGh, admitted_store, create
from tests.test_hh_workrun import SHA, FakeWorkGh, fake_worker_user, make_dispatcher, ok_turn
from tests.test_hh_workrun_r3 import UidLauncher, fake_bundle, make_real_git, seed_handoff
from tools.hh import workrun


class Interrupted(BaseException):
    """Simulate process death, not a recoverable Slack error."""


def test_crash_in_second_attempt_replies_cannot_publish_first_attempt(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"]
    git, runner = make_real_git(tmp_path)
    handoff = Path(git.handoff_path(REPO, 1))

    class LeaveBundleThenFail(UidLauncher):
        def run_turn(self, **kwargs):
            out = handoff / "out"
            (out / "1" / "work.bundle").write_bytes(fake_bundle())
            return {"exit": 1}

    launcher = LeaveBundleThenFail()

    def replies(channel, thread_ts, *args):
        if st.work_item_by_id(1)["attempts"] == 2:
            assert st.work_item_by_id(1)["state"] == "working"
            assert not (handoff / "out" / "1").exists()
            assert (handoff / "out" / "2").is_dir()
            raise Interrupted()
        return [{"ts": thread_ts, "user": "USTAFF1", "text": "Кнопка не работает"}], None

    gh = FakeWorkGh()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, git=git, launcher=launcher, gh=gh, replies=replies)
    dispatcher.run_once()
    assert st.work_item_by_id(1)["state"] == "queued"
    with pytest.raises(Interrupted):
        dispatcher.run_once()
    assert st.work_item_by_id(1)["attempts"] == 2

    restarted, _, _ = make_dispatcher(tmp_path, st=st, git=git, launcher=launcher, gh=gh)
    restarted.reconcile()
    assert not runner.with_word("push")
    assert st.work_item_by_id(1)["state"] == "failed"
    assert not handoff.exists()


@pytest.mark.parametrize("success", [True, False], ids=["proposed", "failed"])
def test_snapshot_decodes_masks_and_disappears_when_settled(tmp_path, monkeypatch, success):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"]
    git, _ = make_real_git(tmp_path)
    handoff = Path(git.handoff_path(REPO, 1))
    snapshots = []

    class ReadSnapshot(UidLauncher):
        def run_turn(self, **kwargs):
            path = handoff / "in" / "complaint.md"
            snapshots.append((path.read_text(), path.stat()))
            if not success:
                return {"exit": 1}
            out = handoff / "out"
            (out / "1" / "work.bundle").write_bytes(fake_bundle())
            real_import = git.import_branch

            def import_as_fixture_owner(*args, **kwargs):
                # The fake worker wrote the bundle as the test UID.
                with monkeypatch.context() as patch:
                    fake_worker_user(patch, uid=os.getuid())
                    return real_import(*args, **kwargs)

            monkeypatch.setattr(git, "import_branch", import_as_fixture_owner)
            return ok_turn()

    def replies(channel, thread_ts, *args):
        return [{"ts": thread_ts, "user": "USTAFF1", "text":
                 "&lt;https://example.invalid/order?email=alice%40example.invalid&amp;x=hidden#fragment|заказ&gt; "
                 "https://example.invalid/record#hidden alice%40example.invalid"}], None

    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, git=git, launcher=ReadSnapshot(), replies=replies)
    dispatcher.run_once()
    if not success:
        dispatcher.run_once()
    assert st.work_item_by_id(1)["state"] == ("proposed" if success else "failed")
    assert len(snapshots) == (1 if success else 2)
    for text, info in snapshots:
        assert text == "Жалоба: [ссылка] [ссылка] [почта скрыта]\n\n"
        assert not stat.S_IMODE(info.st_mode) & 0o022
        assert info.st_uid == os.geteuid()
    assert not handoff.exists()


def test_start_sweeps_handoffs_without_live_rows(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"]
    assert st.claim_work_run(1, "hh/work-1", now=1000.0)
    assert st.fail_work_item(1, reason="deadline", now=1000.0)
    git, _ = make_real_git(tmp_path)
    failed = seed_handoff(git, REPO, 1)
    orphan = seed_handoff(git, REPO, 2)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, git=git)

    dispatcher.start()
    dispatcher.stop()

    assert not dispatcher.thread_alive()
    assert not failed.exists() and not orphan.exists()


@pytest.mark.parametrize("kind", ["oversize", "extra-ref", "unknown-capability"])
def test_bad_header_is_rejected_before_any_git_call(tmp_path, monkeypatch, kind):
    fake_worker_user(monkeypatch, uid=os.getuid())
    git, runner = make_real_git(tmp_path)
    header, pack = fake_bundle().split(b"\n\n")
    extra_ref = b"\n" + b"e" * 40 + b" refs/heads/extra"
    if kind == "oversize":
        # Exactly 91,907 header bytes, including the blank line.
        header += extra_ref * 1500
        header += b"x" * (91_907 - len(header) - 2)
    elif kind == "extra-ref":
        header += extra_ref
    else:
        header = header.replace(b"# v2 git bundle", b"# v3 git bundle\n@filter=blob:none")
    seed_handoff(git, REPO, 1, bundle=header + b"\n\n" + pack)
    tip, detail = git.import_branch(REPO, 1, "hh/work-1", worker_user="hh-worker", attempt=1)
    assert not runner.calls
    assert tip is None and detail is not None


def test_v3_matching_object_format_uses_one_bounded_git_runner(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, uid=os.getuid())
    git, runner = make_real_git(tmp_path)
    bundle = fake_bundle().replace(b"# v2 git bundle", b"# v3 git bundle\n@object-format=sha1")
    seed_handoff(git, REPO, 1, bundle=bundle)

    assert git.import_branch(REPO, 1, "hh/work-1", worker_user="hh-worker", attempt=1) == (SHA, None)
    calls = [*runner.with_word("list-heads"), *runner.with_word("verify"),
             *(call for call in runner.with_word("fetch") if "fetch.fsckObjects=true" in call["argv"])]
    assert len(calls) == 4
    for call in calls:
        assert call["argv"][:5] == list(workrun.QUARANTINE_LIMITS)
        assert call["timeout"] == workrun.QUARANTINE_TIMEOUT_S
        assert 0 < call["output_limit"] == workrun.QUARANTINE_OUTPUT_BYTES
