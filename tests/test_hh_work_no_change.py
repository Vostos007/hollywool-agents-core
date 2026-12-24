"""Slice 2 of the work dispatcher: verdict «без правки», quiet window, freshness.

Contract pinned here:
- a valid out/<attempt>/verdict.json ends the item `no-change`: nothing is
  pushed, no PR, NOTHING goes into the staff thread; the owner digest line
  carries the reason and the masked, clipped note (`insufficient-evidence`
  additionally marked «нужен человек»);
- verdict + bundle at once → `failed` `ambiguous-result`, nothing published;
  a broken verdict (bad JSON, extra key, foreign enum, over-long note, too
  large, wrong owner, not a regular file) is an attempt error like a broken
  bundle — the read uses the bundle's own size/owner/type discipline;
- a no-change row is terminal: a restart (reconcile + run_once) never
  relaunches the turn and never duplicates the digest line;
- the quiet window ([work] quiet_s; default 1800, broken/negative → 1800,
  0 = off) gates the claim: no attempt is spent, the item stays queued with
  reason `quiet-window` and does not block the queue; a Slack read error
  fails closed — the item waits;
- issue freshness (`gh issue view <n> -R <repo> --json state`, fixed argv
  through the gh runner): closed before claim → `cancelled` without a
  launch; closed after build → not pushed; a gh error defers (item waits /
  publication deferred, bounded by push_attempts); a thread that went
  active again after the build defers the publish and on exhaustion fails
  with `thread-active`;
- review round (срез 2, ревью): the stop valve is re-read after EVERY
  network step of the slice — the quiet thread read and the issue probe —
  and again immediately before the push: a stop landing mid-read pushes
  nothing, cancels nothing and spends no publish attempt, on the publish
  path (row stays `working`+built) and before the claim alike;
- the publish path needs PROVEN quiet: an empty walk (no human message)
  defers fail closed (`thread-unknown`), while the pre-claim path still
  treats «no people» as nothing to wait for;
- only the exact issue state OPEN allows publication, CLOSED cancels, and
  any other state word defers exactly like a gh error;
- a wrong TYPE of any verdict field (an unhashable reason, `note: null`)
  is a broken verdict, and an exception escaping the result parse settles
  as an ordinary move error — the row never stays `working` on the slot.
"""
import json
import os
from pathlib import Path

import pytest

from tests.test_hh_listener import FakePoster
from tests.test_hh_ticket import FakeGh, INTAKE, REPO, admitted_store, create
from tests.test_hh_workrun import (
    OWNER,
    SHA,
    WORK_ROUTES,
    FakeBundleGit,
    FakeLauncher,
    FakeWorkGh,
    admitted_two,
    fake_worker_user,
    make_dispatcher,
    ticket_for,
)
from tools.hh import routing, workrun
from tools.hh.slack_ops import SlackError

VALID_VERDICT = b'{"outcome": "no-change", "reason": "data-issue"}'


@pytest.fixture(params=[True, False])
def asked(monkeypatch, request):
    """What the probe before a launch asks for: with `[cases]` the assignees too."""
    monkeypatch.setitem(WORK_ROUTES, "cases", {"enabled": request.param})
    return "state,assignees" if request.param else "state"


def routes_with(quiet_s):
    """WORK_ROUTES with the quiet window replaced (None = the 1800 default)."""
    work = {key: value for key, value in WORK_ROUTES["work"].items() if key != "quiet_s"}
    if quiet_s is not None:
        work["quiet_s"] = quiet_s
    return {**WORK_ROUTES, "work": work}


def replies_with(human_ts):
    """A thread whose last human reply sits at human_ts (the trigger stays)."""

    def replies(channel, thread_ts, limit, cursor=None):
        return [{"ts": thread_ts, "user": "USTAFF1", "text": "жалоба"},
                {"ts": human_ts, "user": "USTAFF1", "text": "ответ сотрудника"}], None

    return replies


def broken_replies(channel, thread_ts, limit, cursor=None):
    raise SlackError()


def built_row(st):
    """A claimed row with the built marker: only publish steps may touch it."""
    row = st.work_item(INTAKE, "10.0")
    branch = f"hh/work-{row['id']}"
    assert st.claim_work_run(row["id"], branch, now=10.0, turn_deadline=20000.0)
    assert st.mark_work_built(row["id"], sha=SHA, now=11.0)
    return st.work_item(INTAKE, "10.0")


# --- the verdict config: quiet_s shapes --------------------------------------

def test_quiet_s_config_shapes():
    assert routing.WORK_QUIET_S == 1800.0
    for routes in ({}, {"work": {}}, {"work": {"quiet_s": "junk"}},
                   {"work": {"quiet_s": None}}, {"work": {"quiet_s": -5}},
                   {"work": {"quiet_s": True}}):
        assert routing.work_quiet_s(routes) == 1800.0
    assert routing.work_quiet_s({"work": {"quiet_s": 0}}) == 0.0
    assert routing.work_quiet_s({"work": {"quiet_s": 300}}) == 300.0
    assert routing.work_quiet_s({"work": {"quiet_s": 0.5}}) == 0.5
    # inf держит очередь вечно, nan ломает сравнения: как прочий мусор — откат к умолчанию
    assert routing.work_quiet_s({"work": {"quiet_s": float("inf")}}) == 1800.0
    assert routing.work_quiet_s({"work": {"quiet_s": float("nan")}}) == 1800.0
    # целое вне диапазона float (TOML его принимает) — тоже мусор, не OverflowError
    assert routing.work_quiet_s({"work": {"quiet_s": -10 ** 310}}) == 1800.0
    assert routing.work_quiet_s({"work": {"quiet_s": 10 ** 310}}) == 1800.0


# --- a valid verdict: terminal no-change, nothing published ------------------

def test_valid_verdict_ends_no_change_without_publish(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher, poster = FakeLauncher(), FakePoster()
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(verdict={"outcome": "no-change", "reason": "data-issue",
                                 "note": "причина в данных: телефон +7 999 123-45-67"})
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh,
                                       git=git, poster=poster)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("no-change", "data-issue", 1)
    assert not any(call[0] == "push" for call in git.calls)  # nothing pushed
    assert gh.create_pr_calls == []                          # no PR
    assert poster.posts == []                                # nothing in the staff thread
    assert poster.private == []                              # the result rides the digest only
    (digest,) = st.watch_queue_items()
    assert (digest["channel"], digest["ts"]) == (INTAKE, "10.0-no-change")
    assert (digest["route"], digest["urgency"]) == ("owner", "today")
    summary = digest["summary"]
    assert "issue #101" in summary and "data-issue" in summary
    assert "123-45-67" not in summary and "+7 999" not in summary  # the note is masked
    assert "…45-67" in summary or "...45-67" in summary


def test_insufficient_evidence_verdict_is_marked_for_a_human(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    git = FakeBundleGit(verdict={"outcome": "no-change", "reason": "insufficient-evidence"})
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=FakeWorkGh(prs=[]), git=git)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("no-change", "insufficient-evidence")
    (digest,) = st.watch_queue_items()
    assert "insufficient-evidence" in digest["summary"]
    assert "Нужен человек" in digest["summary"]


def test_no_change_row_is_terminal_across_a_restart(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    git = FakeBundleGit(verdict={"outcome": "no-change", "reason": "duplicate"})
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=FakeWorkGh(prs=[]),
                                       git=git)
    assert dispatcher.run_once() is True
    assert st.work_item(INTAKE, "10.0")["state"] == "no-change"
    restarted, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=FakeWorkGh(prs=[]),
                                      git=git)
    restarted.reconcile()
    assert restarted.run_once() is False
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("no-change", "duplicate", 1)
    assert len(launcher.calls) == 1           # the one turn, never a second
    assert len(st.watch_queue_items()) == 1   # one digest line, not two


@pytest.mark.parametrize("detail", ["ambiguous-result", "verdict-schema", "verdict-json",
                                    "verdict-too-large", "verdict-owner"])
def test_broken_or_double_verdict_fails_like_a_broken_bundle(tmp_path, monkeypatch, detail):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher, poster = FakeLauncher(), FakePoster()
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(verdict_detail=detail, tip=SHA)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh, git=git,
                                       poster=poster)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("failed", detail, 1)
    assert not any(call[0] == "push" for call in git.calls)  # nothing published
    assert gh.create_pr_calls == []
    assert len(poster.posts) == 1  # the ordinary failure notice, nothing more


def test_unreadable_verdict_retries_once_then_fails(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    poster = FakePoster()
    git = FakeBundleGit(verdict_detail="verdict-unreadable")
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=FakeWorkGh(prs=[]), git=git,
                                       poster=poster)
    dispatcher.run_once()
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"], row["reason"]) == ("queued", 1, "verdict-unreadable")
    assert poster.posts == []  # a retry owes no message
    dispatcher.run_once()
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["attempts"], final["reason"]) == \
        ("failed", 2, "verdict-unreadable")
    assert len(poster.posts) == 1


class ParsingVerdictGit(FakeBundleGit):
    """FakeBundleGit whose read_verdict runs the REAL _parse_verdict on a
    fixed payload — the review-2 repro escaped exactly from that parse."""

    def __init__(self, payload: bytes):
        super().__init__(tip=SHA)
        self._payload = payload

    def read_verdict(self, repo, item_id, worker_user="", *, attempt):
        self.calls.append(("verdict", repo, item_id, attempt))
        return workrun._parse_verdict(self._payload)


def test_unhashable_reason_is_an_ordinary_verdict_error(tmp_path, monkeypatch):
    # review 2, the repro, end to end: a reason given as an array once
    # raised TypeError at the set-membership test, escaped run_once and
    # left the row `working` on the single slot until the deadline. Now it
    # is a broken verdict like any other: the item fails, nothing is
    # published, the slot is free.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    gh = FakeWorkGh(prs=[])
    git = ParsingVerdictGit(b'{"outcome": "no-change", "reason": ["data-issue"]}')
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git)
    assert dispatcher.run_once() is True  # no exception escapes the parse
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["reason"], final["attempts"]) == \
        ("failed", "verdict-schema", 1)
    assert not any(call[0] == "push" for call in git.calls)
    assert gh.create_pr_calls == []
    assert st.working_work_items() == []  # the single slot is free, not stuck


def test_result_parse_exception_settles_as_a_move_error(tmp_path, monkeypatch):
    # review 2, the insurance: an exception escaping the result parse —
    # beyond the typed detail words — settles as an ordinary move error:
    # requeued with the attempt spent, then failed at the ceiling. The row
    # is never left `working` to repeat the exception on every reconcile.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    assert st.claim_work_run(row["id"], f"hh/work-{row['id']}", now=10.0,
                             turn_deadline=20000.0)

    class ExplodingVerdictGit(FakeBundleGit):
        def read_verdict(self, repo, item_id, worker_user="", *, attempt):
            self.calls.append(("verdict", repo, item_id, attempt))
            raise TypeError("unhashable type: 'list'")

    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=FakeWorkGh(prs=[]),
                                       git=ExplodingVerdictGit(tip=SHA))
    dispatcher.reconcile()  # the restart-recovery path the review traced
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["attempts"], fresh["reason"]) == \
        ("queued", 1, "verdict-unreadable")
    assert st.working_work_items() == []  # the slot was freed, not held
    assert dispatcher.run_once() is True  # the retry hits the same bug → failed
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["reason"], final["attempts"]) == \
        ("failed", "verdict-unreadable", 2)


# --- the real read: same discipline as the bundle ----------------------------

def make_verdict_git(tmp_path, monkeypatch, *, uid=None):
    fake_worker_user(monkeypatch, uid=os.getuid() if uid is None else uid)
    git = workrun.BundleGitSide(runner=None, root=tmp_path / "workruns")
    out = Path(git.handoff_path(REPO, 1)) / "out" / "1"
    out.mkdir(parents=True)
    return git, out


@pytest.mark.parametrize("payload,want", [
    (b'{"outcome": "no-change", "reason": "data-issue"}', "ok"),
    (b'{"outcome": "no-change", "reason": "duplicate", "note": ""}', "ok"),
    (b'{"outcome": "no-change", "reason": "not-a-code-defect", "note": "'
     + b"x" * 300 + b'"}', "ok"),
    (b'{"outcome": "no-change", "reason": "not-a-code-defect", "note": "'
     + b"x" * 301 + b'"}', "verdict-schema"),
    (b'{"outcome": "no-change", "reason": "weird"}', "verdict-schema"),
    (b'{"outcome": "changed", "reason": "data-issue"}', "verdict-schema"),
    (b'{"outcome": "no-change"}', "verdict-schema"),
    (b'{"reason": "data-issue"}', "verdict-schema"),
    (b'{"outcome": "no-change", "reason": "data-issue", "extra": 1}', "verdict-schema"),
    (b'{"outcome": "no-change", "reason": "data-issue", "note": 7}', "verdict-schema"),
    # review 2: a WRONG TYPE of any field is a broken verdict, never a
    # TypeError at the set-membership test (an array reason once did)
    (b'{"outcome": "no-change", "reason": ["data-issue"]}', "verdict-schema"),
    (b'{"outcome": "no-change", "reason": {"word": "data-issue"}}', "verdict-schema"),
    (b'{"outcome": "no-change", "reason": 7}', "verdict-schema"),
    (b'{"outcome": 7, "reason": "data-issue"}', "verdict-schema"),
    # review 5: a present note must be a str — null is not one
    (b'{"outcome": "no-change", "reason": "data-issue", "note": null}', "verdict-schema"),
    (b'{"outcome": "no-change", "reason": "data-issue", "note": ["x"]}', "verdict-schema"),
    (b"not json", "verdict-json"),
    (b"", "verdict-json"),
    (b'["no-change"]', "verdict-schema"),
])
def test_verdict_file_schema(tmp_path, monkeypatch, payload, want):
    git, out = make_verdict_git(tmp_path, monkeypatch)
    (out / "verdict.json").write_bytes(payload)
    verdict, detail = git.read_verdict(REPO, 1, "hh-worker", attempt=1)
    if want == "ok":
        assert detail is None and verdict["outcome"] == "no-change"
        assert verdict["reason"] in workrun.VERDICT_REASONS
    else:
        assert (verdict, detail) == (None, want)


def test_verdict_absent_is_not_an_error(tmp_path, monkeypatch):
    git, out = make_verdict_git(tmp_path, monkeypatch)
    assert git.read_verdict(REPO, 1, "hh-worker", attempt=1) == (None, "no-verdict")


def test_verdict_json_broken_is_verdict_json(tmp_path, monkeypatch):
    # a payload that parses as JSON but is not a dict is a schema error;
    # bytes that do not parse at all are verdict-json
    git, out = make_verdict_git(tmp_path, monkeypatch)
    (out / "verdict.json").write_bytes(b"{not json")
    assert git.read_verdict(REPO, 1, "hh-worker", attempt=1) == (None, "verdict-json")


def test_verdict_too_large_is_refused(tmp_path, monkeypatch):
    git, out = make_verdict_git(tmp_path, monkeypatch)
    (out / "verdict.json").write_bytes(b"x" * (workrun.WORK_VERDICT_MAX_BYTES + 1))
    assert git.read_verdict(REPO, 1, "hh-worker", attempt=1) == (None, "verdict-too-large")


def test_verdict_owned_by_another_uid_is_refused(tmp_path, monkeypatch):
    git, out = make_verdict_git(tmp_path, monkeypatch, uid=os.getuid() + 4242)
    (out / "verdict.json").write_bytes(VALID_VERDICT)
    assert git.read_verdict(REPO, 1, "hh-worker", attempt=1) == (None, "verdict-owner")


def test_verdict_next_to_a_bundle_is_ambiguous(tmp_path, monkeypatch):
    git, out = make_verdict_git(tmp_path, monkeypatch)
    (out / "verdict.json").write_bytes(VALID_VERDICT)
    (out / "work.bundle").write_bytes(b"PACK-fake-bundle")
    assert git.read_verdict(REPO, 1, "hh-worker", attempt=1) == (None, "ambiguous-result")


def test_verdict_fifo_is_refused(tmp_path, monkeypatch):
    git, out = make_verdict_git(tmp_path, monkeypatch)
    os.mkfifo(out / "verdict.json")
    assert git.read_verdict(REPO, 1, "hh-worker", attempt=1) == (None, "verdict-unreadable")


def test_verdict_symlink_is_refused(tmp_path, monkeypatch):
    git, out = make_verdict_git(tmp_path, monkeypatch)
    real = out / "real.json"
    real.write_bytes(VALID_VERDICT)
    (out / "verdict.json").symlink_to(real)
    assert git.read_verdict(REPO, 1, "hh-worker", attempt=1) == (None, "verdict-unreadable")


def test_verdict_read_validates_repo_and_worker(tmp_path, monkeypatch):
    git, out = make_verdict_git(tmp_path, monkeypatch)
    (out / "verdict.json").write_bytes(VALID_VERDICT)
    assert git.read_verdict("not a repo", 1, "hh-worker", attempt=1) == (None, "repo")
    assert git.read_verdict(REPO, 1, "", attempt=1) == (None, "worker-uid")


# --- the quiet window before the claim ----------------------------------------

def test_quiet_window_blocks_claim_without_spending_attempt(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_two(tmp_path)
    gh = FakeWorkGh(prs=[])
    assert ticket_for(st, gh, "T1", "10.0")["ok"] is True
    assert ticket_for(st, gh, "T2", "11.0")["ok"] is True
    launcher = FakeLauncher()

    def replies(channel, thread_ts, limit, cursor=None):
        # 10.0 got a fresh human reply a second ago; 11.0 is long quiet
        human = "999.0" if thread_ts == "10.0" else "11.5"
        return [{"ts": thread_ts, "user": "USTAFF1", "text": "жалоба"},
                {"ts": human, "user": "USTAFF1", "text": "ещё сообщение"}], None

    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh,
                                       routes=routes_with(60), replies=replies)
    assert dispatcher.run_once() is True
    waiting = st.work_item(INTAKE, "10.0")
    assert (waiting["state"], waiting["attempts"], waiting["reason"]) == \
        ("queued", 0, "quiet-window")  # the claim was never called
    ready = st.work_item(INTAKE, "11.0")
    assert ready["state"] == "proposed" and ready["attempts"] == 1  # the queue moved on
    assert len(launcher.calls) == 1


def test_quiet_window_default_1800_waits_on_a_fresh_reply(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                       routes=routes_with(None), now=lambda: 10000.0,
                                       replies=replies_with("9500.0"))
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"], row["reason"]) == ("queued", 0, "quiet-window")
    assert launcher.calls == []


def test_quiet_window_default_1800_passes_on_an_old_thread(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                       routes=routes_with(None), now=lambda: 10000.0)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert row["state"] == "proposed" and row["attempts"] == 1
    assert len(launcher.calls) == 1


def test_quiet_window_zero_disables_the_gate(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                       routes=routes_with(0), now=lambda: 10000.0,
                                       replies=replies_with("9999.0"))
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert row["state"] == "proposed" and row["attempts"] == 1


def test_quiet_window_slack_error_fails_closed(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                       routes=routes_with(60), replies=broken_replies)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"], row["reason"]) == ("queued", 0, "quiet-window")
    assert launcher.calls == []


# --- freshness: the GitHub issue state ----------------------------------------

def test_issue_closed_before_launch_cancels_without_claim(tmp_path, monkeypatch, asked):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher, poster = FakeLauncher(), FakePoster()
    gh = FakeWorkGh(prs=[], issue_state="CLOSED")
    git = FakeBundleGit(tip=SHA)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh, git=git,
                                       poster=poster)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("cancelled", "issue-closed", 0)
    assert gh.issue_view_calls == [["issue", "view", "101", "-R", REPO, "--json", asked]]
    assert launcher.calls == []  # no launch, no attempt spent
    assert git.calls == []       # not even the hand-off was prepared
    assert gh.create_pr_calls == []
    assert poster.posts == [] and poster.private == []
    (digest,) = st.watch_queue_items()
    assert (digest["channel"], digest["ts"]) == (INTAKE, "10.0-cancelled")
    assert "отменён" in digest["summary"] and "issue #101" in digest["summary"]


def test_issue_closed_after_build_is_not_pushed(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[], issue_state="CLOSED")
    git = FakeBundleGit(tip=SHA)
    poster = FakePoster()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git, poster=poster)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["reason"]) == ("cancelled", "issue-closed")
    assert gh.issue_view_calls == [["issue", "view", "101", "-R", REPO, "--json", "state"]]
    assert not any(call[0] == "push" for call in git.calls)  # the branch stays local
    assert gh.create_pr_calls == []
    assert poster.posts == [] and poster.private == []
    (digest,) = st.watch_queue_items()
    assert (digest["channel"], digest["ts"]) == (INTAKE, "10.0-cancelled")


def test_gh_error_before_claim_leaves_the_item_waiting(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    gh = FakeWorkGh(prs=[], fail_issue=True)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"], row["reason"]) == ("queued", 0, "issue-fresh")
    assert launcher.calls == []


def test_gh_error_before_publish_defers_bounded(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[], fail_issue=True)
    git = FakeBundleGit(tip=SHA)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["push_attempts"] == 1
    assert not any(call[0] == "push" for call in git.calls)  # never a blind push
    for _ in range(workrun.MAX_PUBLISH_ATTEMPTS):
        dispatcher.reconcile()
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["reason"]) == ("failed", "issue-fresh")


@pytest.mark.parametrize("state", ["", "open", "MERGED"])
def test_publish_defers_on_any_non_exact_issue_state(tmp_path, monkeypatch, state):
    # review 4: only the EXACT 'OPEN' allows publication, 'CLOSED' cancels;
    # any other state word — empty, lowercase, unknown — is an error and
    # defers the publication, bounded, never a blind push.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[], issue_state=state)
    git = FakeBundleGit(tip=SHA)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["push_attempts"] == 1  # deferred
    assert not any(call[0] == "push" for call in git.calls)
    assert gh.create_pr_calls == []
    for _ in range(workrun.MAX_PUBLISH_ATTEMPTS):
        dispatcher.reconcile()
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["reason"]) == ("failed", "issue-fresh")


@pytest.mark.parametrize("cases_on", [True, False])
def test_issue_assigned_to_a_person_is_left_to_them(tmp_path, monkeypatch, cases_on):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    gh = FakeWorkGh(prs=[])
    plain = gh.run
    gh.run = lambda argv: ({"exit": 0, "stdout": b'{"state": "OPEN", "assignees": [{"login": "someone"}]}',
                            "stderr": b"", "timeout": False} if argv[:2] == ["issue", "view"] else plain(argv))
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh,
                                       routes={**WORK_ROUTES, "cases": {"enabled": cases_on}})
    dispatcher.run_once()
    row = st.work_item(INTAKE, "10.0")
    assert (row["reason"] == "taken") is cases_on
    assert (launcher.calls == []) is cases_on
    if cases_on:
        assert (row["state"], row["attempts"]) == ("refused", 0)


def test_pre_claim_non_exact_issue_state_leaves_the_item_waiting(tmp_path, monkeypatch, asked):
    # review 4 on the pre-claim gate: a non-exact state word behaves exactly
    # like a gh error — the item waits with `issue-fresh`, no attempt, no
    # launch.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    gh = FakeWorkGh(prs=[], issue_state="open")  # lowercase is not OPEN
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"], row["reason"]) == ("queued", 0, "issue-fresh")
    assert gh.issue_view_calls == [["issue", "view", "101", "-R", REPO, "--json", asked]]
    assert launcher.calls == []


# --- the stop valve across the slice-2 network steps (review 1) ----------------

def test_stop_landing_during_the_quiet_read_blocks_the_push(tmp_path, monkeypatch):
    # the review repro: «ходы стоп» lands DURING the quiet Slack read of a
    # built row — the push is not called, no publish attempt is spent,
    # nothing is posted; the row stays `working`+built and the idempotent
    # publish resumes after «ходы пуск».
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(tip=SHA)
    poster = FakePoster()
    state = {"armed": True}

    def replies_closing_valve(channel, thread_ts, limit, cursor=None):
        if state["armed"]:  # the stop lands DURING this one read, then never again
            state["armed"] = False
            st.set_work_runs_stopped(True, user_id=OWNER, now=1000.0)
        return [{"ts": thread_ts, "user": "USTAFF1", "text": "жалоба"}], None

    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git, poster=poster,
                                       routes=routes_with(60), replies=replies_closing_valve)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["built_at"] is not None
    assert not any(call[0] == "push" for call in git.calls)  # THE push never ran
    assert len([c for c in git.calls if c[0] == "push"]) == 0
    assert gh.create_pr_calls == []
    assert fresh["push_attempts"] == 0  # nothing spent
    assert poster.posts == [] and poster.private == []
    assert st.watch_queue_items() == []
    # after «ходы пуск» the publish resumes and proposes
    st.set_work_runs_stopped(False, user_id=OWNER, now=1001.0)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "proposed" and fresh["pr"] == 7
    assert len([c for c in git.calls if c[0] == "push"]) == 1


def test_stop_landing_during_the_issue_probe_blocks_the_push(tmp_path, monkeypatch):
    # review 1, the other slice-2 network step: a stop landing during the
    # issue state probe blocks the push (and the defer) the same way —
    # nothing is published and nothing is spent.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(tip=SHA)
    poster = FakePoster()
    real_run = gh.run
    state = {"armed": True}

    def run_closes_valve(argv):
        if state["armed"] and argv[:2] == ["issue", "view"]:  # this one probe, never again
            state["armed"] = False
            st.set_work_runs_stopped(True, user_id=OWNER, now=1000.0)
        return real_run(argv)

    gh.run = run_closes_valve
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git, poster=poster)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["built_at"] is not None
    assert fresh["push_attempts"] == 0  # not even a defer was spent
    assert not any(call[0] == "push" for call in git.calls)
    assert gh.create_pr_calls == []
    assert poster.posts == [] and poster.private == []
    assert st.watch_queue_items() == []
    # after «ходы пуск» the publish resumes and proposes
    st.set_work_runs_stopped(False, user_id=OWNER, now=1001.0)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "proposed" and fresh["pr"] == 7


def test_stop_during_the_issue_probe_holds_the_cancel_decision(tmp_path, monkeypatch):
    # review 1 + the slice-1 decision principle: the issue-closed CANCEL is
    # a publish-path decision, taken only with the valve open. A stop
    # landing mid-probe leaves the row `working`+built with no digest row;
    # after «ходы пуск» the closed issue cancels.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[], issue_state="CLOSED")
    poster = FakePoster()
    real_run = gh.run
    state = {"armed": True}

    def run_closes_valve(argv):
        if state["armed"] and argv[:2] == ["issue", "view"]:
            state["armed"] = False
            st.set_work_runs_stopped(True, user_id=OWNER, now=1000.0)
        return real_run(argv)

    gh.run = run_closes_valve
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, poster=poster,
                                       git=FakeBundleGit(tip=SHA))
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["built_at"] is not None
    assert fresh["reason"] != "issue-closed"
    assert poster.posts == [] and poster.private == []
    assert st.watch_queue_items() == []
    st.set_work_runs_stopped(False, user_id=OWNER, now=1001.0)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["reason"]) == ("cancelled", "issue-closed")


def test_stop_during_the_pre_claim_quiet_read_skips_the_item(tmp_path, monkeypatch):
    # review 1 on the pre-claim gates: a stop landing during the quiet read
    # skips the item — the issue probe is never made, no attempt is spent —
    # and the item stays queued; after «ходы пуск» it runs normally.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    gh = FakeWorkGh(prs=[])
    state = {"armed": True}

    def replies_closing_valve(channel, thread_ts, limit, cursor=None):
        if state["armed"]:
            state["armed"] = False
            st.set_work_runs_stopped(True, user_id=OWNER, now=1000.0)
        return [{"ts": thread_ts, "user": "USTAFF1", "text": "жалоба"}], None

    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh,
                                       routes=routes_with(60), replies=replies_closing_valve)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"]) == ("queued", 0)
    assert gh.issue_view_calls == []  # the probe was never made
    assert launcher.calls == []
    st.set_work_runs_stopped(False, user_id=OWNER, now=1001.0)
    assert dispatcher.run_once() is True
    assert st.work_item(INTAKE, "10.0")["state"] == "proposed"


def test_stop_during_the_pre_claim_issue_probe_holds_the_cancel(tmp_path, monkeypatch):
    # review 1 on the pre-claim gates: the issue-closed cancel decision is
    # held while the valve is closed — the item stays queued, nothing is
    # cancelled and no digest row is written; after «ходы пуск» the closed
    # issue cancels without a launch.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    gh = FakeWorkGh(prs=[], issue_state="CLOSED")
    real_run = gh.run
    state = {"armed": True}

    def run_closes_valve(argv):
        if state["armed"] and argv[:2] == ["issue", "view"]:
            state["armed"] = False
            st.set_work_runs_stopped(True, user_id=OWNER, now=1000.0)
        return real_run(argv)

    gh.run = run_closes_valve
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"]) == ("queued", 0)  # NOT cancelled
    assert st.watch_queue_items() == []
    assert launcher.calls == []
    st.set_work_runs_stopped(False, user_id=OWNER, now=1001.0)
    assert dispatcher.run_once() is True
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["reason"], final["attempts"]) == \
        ("cancelled", "issue-closed", 0)
    assert launcher.calls == []


# --- the thread went active again after the build -----------------------------

def test_new_human_message_after_build_defers_then_fails_thread_active(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(tip=SHA)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git,
                                       routes=routes_with(60), replies=replies_with("999.0"))
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["push_attempts"] == 1  # deferred, not pushed
    assert not any(call[0] == "push" for call in git.calls)
    assert gh.create_pr_calls == []
    for _ in range(workrun.MAX_PUBLISH_ATTEMPTS):
        dispatcher.reconcile()
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["reason"]) == ("failed", "thread-active")


def empty_replies(channel, thread_ts, limit, cursor=None):
    return [], None  # an empty page proves nothing about silence


def test_publish_defers_when_the_thread_read_proves_nothing(tmp_path, monkeypatch):
    # review 3: on the publication path an empty walk (no human message at
    # all) is NOT proof of silence — the built row defers fail closed and
    # on exhaustion fails `thread-unknown`; never a blind push.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(tip=SHA)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git,
                                       routes=routes_with(60), replies=empty_replies)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["push_attempts"] == 1  # deferred
    assert not any(call[0] == "push" for call in git.calls)
    assert gh.create_pr_calls == []
    for _ in range(workrun.MAX_PUBLISH_ATTEMPTS):
        dispatcher.reconcile()
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["reason"]) == ("failed", "thread-unknown")


def test_publish_defers_when_the_thread_read_is_broken(tmp_path, monkeypatch):
    # review 3: a broken walk (SlackError) is the same absence of proof on
    # the publish path — `thread-unknown`, fail closed, not the old
    # `thread-active` word that pointed diagnosis at a live thread.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    built_row(st)
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(tip=SHA)
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git,
                                       routes=routes_with(60), replies=broken_replies)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["push_attempts"] == 1
    assert not any(call[0] == "push" for call in git.calls)
    for _ in range(workrun.MAX_PUBLISH_ATTEMPTS):
        dispatcher.reconcile()
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["reason"]) == ("failed", "thread-unknown")


def test_pre_claim_path_does_not_wait_when_no_people_found(tmp_path, monkeypatch):
    # review 3: BEFORE the claim the old behavior stays — a thread with no
    # human message has nothing to wait for: the quiet gate passes, the
    # item proceeds and spends its attempt at the complaint read, which
    # fails closed as ever.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                       routes=routes_with(60), replies=empty_replies)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"], row["reason"]) == ("queued", 1, "complaint")
    assert launcher.calls == []  # the turn never launched: no complaint text


# --- the store: the two new terminal states -----------------------------------

def test_store_no_change_and_cancel_transitions(tmp_path):
    from tools.hh import store as store_mod

    st = store_mod.Store(tmp_path / "state.db")
    assert st.enqueue_work_item(INTAKE, "10.0", REPO, 1, "money", now=1) == "queued"
    assert st.claim_work_run(1, "hh/work-1", now=2, turn_deadline=100.0) is True
    assert st.no_change_work_item(1, reason="data-issue", now=3) is True
    row = st.work_item_by_id(1)
    assert (row["state"], row["reason"]) == ("no-change", "data-issue")
    assert st.no_change_work_item(1, reason="duplicate", now=4) is False  # terminal
    assert st.requeue_work_item(1, reason="x", now=5) is False
    assert st.claim_work_run(1, "hh/work-1", now=6) is False
    assert st.enqueue_work_item(INTAKE, "11.0", REPO, 2, "safe", now=7) == "queued"
    assert st.cancel_work_item(2, reason="issue-closed", now=8) is True  # straight from queued
    assert st.work_item_by_id(2)["state"] == "cancelled"
    assert st.claim_work_run(2, "hh/work-2", now=9) is False
    assert "no-change" in store_mod.WORK_ITEM_STATES and "cancelled" in store_mod.WORK_ITEM_STATES


def test_deadline_expiring_during_slack_read_before_publish_blocks_push(tmp_path, monkeypatch):
    # review round 2, finding 1: if turn_deadline expires while reading Slack
    # in _publish, the dispatcher must settle deadline WITHOUT pushing.
    from tools.hh.store import Store

    fake_worker_user(monkeypatch)
    s = Store(tmp_path / "state.db")
    s.enqueue_work_item(INTAKE, "10.0", REPO, 101, "money")
    built_row(s)
    g = FakeBundleGit()
    d, _, _ = make_dispatcher(
        tmp_path, st=s, git=g, gh=FakeWorkGh(prs=[]),
        now=lambda: 19999.0, routes=routes_with(60),
        replies=lambda *a: (setattr(d, "_now", lambda: 20001.0) or replies_with("11.0")(*a)),
    )
    row = s.work_item_by_id(1)
    d._publish(dict(row, turn_deadline=20000.0), "hh/work-1")
    assert not any(c[0] == "push" for c in g.calls)
    fresh = s.work_item_by_id(1)
    assert (fresh["state"], fresh["reason"]) == ("failed", "deadline")


def test_verdict_note_masks_international_phone(tmp_path):
    # review round 2, note 2: international phones in verdict note are masked.
    masked = workrun.WorkDispatcher._mask_note(None, "Клиент +49 151 12345678")
    assert "+49 151 12345678" not in masked
    assert "56-78" in masked


def test_restart_with_verdict_and_gh_lookup_error_settles_no_change(tmp_path, monkeypatch):
    # review round 3, finding 1: an unbuilt row with a valid verdict.json must
    # settle `no-change` on reconcile even when `gh pr list` fails, instead of
    # holding the slot until deadline and failing with a staff message.
    from tools.hh.store import Store

    fake_worker_user(monkeypatch)
    s = Store(tmp_path / "state.db")
    s.enqueue_work_item(INTAKE, "10.0", REPO, 101, "money")
    s.claim_work_run(1, "hh/work-1", now=10.0, turn_deadline=20000.0)
    g = FakeBundleGit(verdict=json.loads(VALID_VERDICT))
    poster = FakePoster()
    d, _, _ = make_dispatcher(tmp_path, st=s, git=g, gh=FakeWorkGh(fail_pr=True),
                              poster=poster, now=lambda: 1000.0)
    d.reconcile()
    r = s.work_item_by_id(1)
    assert (r["state"], r["reason"]) == ("no-change", "data-issue")
    assert poster.posts == []
    assert not any(c[0] == "push" for c in g.calls)
