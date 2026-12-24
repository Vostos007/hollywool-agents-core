"""Round 5: exercise the dispatcher and the listener-side Git boundary."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import os
import pwd
import stat
from pathlib import Path


import pytest

from tests.test_hh_listener import FakePoster
from tests.test_hh_ticket import INTAKE, REPO, FakeGh, admitted_store, create
from tests.test_hh_workrun import FakeBundleGit, admitted_two, fake_worker_user, make_dispatcher, ticket_for
from tests.test_hh_workrun_r3 import UidLauncher, make_real_git, seed_handoff
from tools.hh import context, workrun

class _Box:
    """Coordinator-inbox test double: records (key, title, body)."""

    def __init__(self, sink):
        self._sink = sink

    def submit(self, key, title, body):
        self._sink.append((key, title, list(body)))
        return True



class ThreadPoster(FakePoster):
    bot_user = "UBOTDEMO"

    def replies(self, channel, thread_ts, limit, cursor=None):
        assert (channel, thread_ts) == (INTAKE, "10.0")
        if cursor is None:
            return [
                {"ts": "10.0", "user": "USTAFF1", "text": "Кнопка не работает"},
                {"ts": "10.1", "user": self.bot_user, "text": "Старый ответ " + "я" * 17000},
            ], "page2"
        assert cursor == "page2"
        return [
            {"ts": "10.2", "user": "USTAFF1",
             "text": "Шаги: +7 (900) 000-00-00, alice@example.invalid, <@UDEMO123>, 4111 1111 1111 1111"},
            {"ts": "10.3", "user": self.bot_user, "bot_id": "BDEMO", "text": "Новый ответ"},
        ], None


def test_worker_receives_masked_bounded_complaint_before_launch(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"]
    git, _runner = make_real_git(tmp_path)
    complaint = Path(git.handoff_path(REPO, 1)) / "in" / "complaint.md"

    class ReadAtLaunch(UidLauncher):
        snapshot = None
        mode = None

        def run_turn(self, **kwargs):
            if complaint.is_file():
                self.snapshot = complaint.read_bytes()
                self.mode = stat.S_IMODE(complaint.stat().st_mode)
            return super().run_turn(**kwargs)

    launcher = ReadAtLaunch()
    poster = ThreadPoster()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, git=git, launcher=launcher,
                                       poster=poster, replies=poster.replies)
    dispatcher.run_once()

    assert launcher.snapshot is not None
    assert len(launcher.snapshot) <= 32 * 1024
    text = launcher.snapshot.decode()
    assert text.index("Кнопка не работает") < text.index("Шаги:") < text.index("Новый ответ")
    assert "Старый ответ" not in text
    assert not any(value in text for value in ("+7 (900)", "alice@example.invalid", "<@UDEMO123>", "4111 1111"))
    assert not launcher.mode & 0o022
    assert "in/complaint.md" in launcher.calls[0]["argv"][-1]


def test_render_exception_hides_only_that_message_and_worker_launches(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"]
    message_text = context._message_text

    def read_message(message):
        if message["ts"] == "10.0":
            raise ValueError("demo render failure")
        return message_text(message)

    monkeypatch.setattr(context, "_message_text", read_message)

    class CaptureHandoff(FakeBundleGit):
        def prepare(self, repo, item_id, *, complaint_text, worker_user):
            self.snapshot = complaint_text
            return super().prepare(repo, item_id, complaint_text=complaint_text, worker_user=worker_user)

    git = CaptureHandoff()
    launcher = UidLauncher()
    poster = ThreadPoster()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, git=git, launcher=launcher,
                                       poster=poster, replies=poster.replies)
    dispatcher.run_once()

    assert len(launcher.calls) == 1
    text = git.snapshot.decode()
    assert text.startswith("Жалоба: [сообщение скрыто]\n\n")
    assert "Кнопка не работает" not in text and "demo render failure" not in text
    assert "Новый ответ" in text


def test_missing_original_complaint_never_launches_the_worker(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"]
    launcher = UidLauncher()
    poster = FakePoster()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, poster=poster,
                                       replies=lambda *args: ([], None))
    dispatcher.run_once()
    dispatcher.run_once()
    row = st.work_item_by_id(1)
    assert (row["state"], row["reason"], row["attempts"]) == ("failed", "complaint", 2)
    assert not launcher.calls
    (notice,) = poster.posts
    assert f"<@{_HH_OWNER}>" not in notice[2]
    assert poster.private == []  # the failed result rides the owner digest, no DM
    (digest,) = [i for i in st.watch_queue_items() if i["ts"] == "10.0-failed"]
    assert (digest["route"], digest["urgency"]) == ("owner", "today")
    assert "issue #101" in digest["summary"]


def test_base_fetch_resets_helpers_and_uses_explicit_gh_credential(tmp_path):
    git, runner = make_real_git(tmp_path)
    worker = pwd.getpwuid(os.getuid()).pw_name
    git.reset_handoff(1, 1, worker_user=worker)
    assert git.prepare("example/demo", 1, complaint_text=b"", worker_user=worker)
    (fetch,) = runner.with_word("fetch")
    argv = fetch["argv"]
    reset = argv.index("credential.helper=")
    helper = argv.index(f"credential.helper={workrun.GH_CRED_HELPER}")
    assert reset < helper < argv.index("fetch")
    assert argv[argv.index("fetch") + 1] == "https://github.com/example/demo.git"
    assert "core.hooksPath=/dev/null" in argv
    assert fetch["env"].get("GIT_CONFIG_GLOBAL") == "/dev/null"


@pytest.mark.parametrize("kill_ok", [True, False], ids=["verified", "unverified"])
def test_expired_row_with_leftovers_sweeps_exact_uid_before_next_item(tmp_path, monkeypatch, kill_ok):
    fake_worker_user(monkeypatch)
    st = admitted_two(tmp_path)
    github = FakeGh()  # one GitHub: every issue has its own number
    assert ticket_for(st, github, "T1", "10.0")["ok"]
    assert ticket_for(st, github, "T2", "11.0")["ok"]
    assert st.claim_work_run(1, "hh/work-1", turn_deadline=99.0, now=90.0)
    launcher = UidLauncher(alive="alive", kill_ok=kill_ok)
    notices = []
    dispatcher, _, poster = make_dispatcher(tmp_path, st=st, launcher=launcher, now=lambda: 100.0,
                                            inbox=_Box(notices))

    dispatcher.reconcile()
    assert st.work_item_by_id(1)["state"] == "failed"
    dispatcher.run_once()
    dispatcher.run_once()
    assert launcher.kill_calls and set(launcher.kill_calls) == {4242}
    if kill_ok:
        assert len(launcher.calls) == 1
        assert st.work_item_by_id(2)["state"] != "queued"
    else:
        assert not launcher.calls
        row = st.work_item_by_id(2)
        assert (row["state"], row["reason"], row["attempts"]) == ("queued", "worker-stuck", 0)
        # Owner complaint 13.12.2026 (class 4) + 17.12.2026: the stuck notice
        # goes to the coordinator inbox (no DM to anyone), never the staff thread.
        assert not [post for post in poster.posts if post[1] == "11.0"]
        (notice,) = [rec for rec in notices if "остановку процессов" in rec[2][0]]
        assert f"<@{_HH_OWNER}>" not in notice[2][0] and _HH_OWNER not in notice[2][0]


def test_quarantine_unpack_starts_git_with_kernel_limits(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, uid=os.getuid())
    git, runner = make_real_git(tmp_path)
    seed_handoff(git, "example/demo", 1)
    assert git.import_branch("example/demo", 1, "hh/work-1", worker_user="hh-worker", attempt=1)[1] is None
    (fetch,) = [call for call in runner.with_word("fetch")
                if any(arg.endswith("import-1.bundle") for arg in call["argv"])]
    argv = fetch["argv"]
    assert Path(argv[0]).name == "prlimit"
    assert argv[1:5] == ["--fsize=67108864:67108864", "--as=1073741824:1073741824", "--cpu=60:60", "--"]
    assert argv[5] == "git"
    assert {"fetch.unpackLimit=1", "transfer.unpackLimit=1",
            "pack.windowMemory=32m", "core.bigFileThreshold=16m"} <= set(argv)
    assert 0 < fetch["timeout"] <= 90


def test_quarantine_timeout_fails_the_item_and_cleans_up(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"]
    git, runner = make_real_git(tmp_path)
    run_git = runner.script

    def run(argv):
        if Path(argv[0]).name == "prlimit" and any(arg.endswith("import-1.bundle") for arg in argv) and "fetch" in argv:
            return {"exit": 124, "stdout": b"", "stderr": b"", "timeout": True}
        return run_git(argv)

    runner.script = run

    class LeaveBundle(UidLauncher):
        def run_turn(self, **kwargs):
            seed_handoff(git, REPO, 1)
            fake_worker_user(monkeypatch, uid=os.getuid())
            return super().run_turn(**kwargs)

    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, git=git, launcher=LeaveBundle())
    dispatcher.run_once()

    row = st.work_item_by_id(1)
    assert (row["state"], row["reason"], row["attempts"]) == ("failed", "quarantine-fetch", 1)
    assert not list((tmp_path / "workruns" / "private").glob("quar-*"))
    assert not runner.with_word("push")
