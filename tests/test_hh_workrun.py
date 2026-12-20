"""workrun: the work-item dispatcher up to `proposed` (PR-1b slice 1).

Everything here pins the slice's contract:
- enqueue: one work item per created ticket whose repo is in the ONE
  [work] repos list (hh-ticket's), idempotent on repeated events; an
  empty/absent list enqueues nothing (dark default);
- the complaint class never gates starting work (R4-3: a limited human
  author's money complaint enqueues); provenance is re-checked at enqueue
  AND again at run — missing, conflicting or connector-marked → `refused`;
- one item in `working` at a time across the bot; a crash-left `working`
  row is settled by the PR lookup (proposed / one retry / failed), never
  by a second run;
- failure path: one retry, then `failed` + one neutral staff message (no
  owner mention) and ONE owner-digest row (never a direct owner DM —
  night pings were the owner's complaint);
- isolation is fail-closed: unset/missing/same-uid worker user or a probe
  that can read the listener's state → no launch, the item stays `queued`
  with reason `isolation-missing`, ONE owner message per outage;
- [work] gate may only be owner-merge (ci-auto is a config error at load);
- no merge command exists anywhere in the new code (grep contract);
  the deny hook and the orchestrator allowlist agree on `gh pr create`
  for task turns and refuse `gh pr merge` at both layers;
- the dispatcher thread is stoppable/joinable like the others, and a work
  turn publishes the busy_until window while heartbeats keep flowing.

Only the boundaries are faked: the launcher, the preflight probes, gh and
Slack (the store and every dispatcher decision are real).
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import dataclasses
import json
import os
import pwd
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_hh_listener import ROUTES, AuditSpy, FakePoster, make_listener
from tests.test_hh_sayd import FakePoster as DmPoster
from tests.test_hh_ticket import (
    CHANNEL_TARGET, DEMO_REPO, FakeGh, INTAKE, MARKER, REPO, admitted_store, create, request,
)
from tools.hh import deny_hook, listener, orchestrator, routing, sayd, watchdog, workrun
from tools.hh import store as store_mod

OWNER = _HH_OWNER
WORK_CLAUDE_BIN = "/usr/local/bin/example-claude"
WORK_ROUTES = {**ROUTES, "work": {"repos": [REPO], "gate": "owner-merge",
                                  "worker_user": "hh-worker",
                                  "claude_bin": WORK_CLAUDE_BIN,
                                  "quiet_s": 0}}
SHA = "a" * 40


def ok_turn() -> dict:
    return {"exit": 0, "stdout": json.dumps({"result": "готово", "is_error": False,
                                             "session_id": "s"}).encode(),
            "stderr": b"", "timeout": False}


class FakeLauncher:
    """Records the launch spec; returns a fixed result or raises."""

    def __init__(self, result=None, raise_exc=None, alive="none"):
        self.calls = []
        self.result = result if result is not None else ok_turn()
        self.raise_exc = raise_exc
        self.alive = alive
        self.kill_calls = []

    def run_turn(self, *, worker_user, home, workdir, argv, env, timeout, cancel=None):
        self.calls.append({"worker_user": worker_user, "home": home, "workdir": workdir,
                           "argv": list(argv), "env": dict(env), "timeout": timeout})
        if self.raise_exc is not None:
            raise self.raise_exc
        return dict(self.result)

    def worker_alive(self, worker_user):
        return self.alive

    def kill_worker(self, worker_user):
        self.kill_calls.append(worker_user)
        self.alive = "none"
        return True


class FakeWorkGh(FakeGh):
    """FakeGh plus the dispatcher's PR side: the adopt-first list (--state
    all), a create that materializes the PR (gh-like behavior), the
    issue-view freshness probe of slice 2 and the open-PR ceiling list of
    slice 4 (`open_heads`, branch names of OPEN bot PRs)."""

    def __init__(self, prs=None, fail_pr=False, fail_create=False, issue_state="OPEN",
                 fail_issue=False, open_heads=None, fail_open=False, **kwargs):
        super().__init__(**kwargs)
        self.prs = list(prs or [])
        self.fail_pr = fail_pr
        self.fail_create = fail_create
        self.issue_state = issue_state
        self.fail_issue = fail_issue
        self.open_heads = list(open_heads or [])
        self.fail_open = fail_open
        self.pr_calls = []
        self.open_pr_calls = []
        self.create_pr_calls = []
        self.issue_view_calls = []
        self.next_pr = 7

    def run(self, argv):
        if argv[:2] == ["pr", "list"]:
            if "--head" not in argv:
                # slice 4: the open-PR ceiling probe (state open, no head)
                self.open_pr_calls.append(list(argv))
                if self.fail_open:
                    return {"exit": 1, "stdout": b"", "stderr": b"gh: auth", "timeout": False}
                return {"exit": 0,
                        "stdout": json.dumps([{"headRefName": head}
                                              for head in self.open_heads]).encode(),
                        "stderr": b"", "timeout": False}
            self.pr_calls.append(list(argv))
            if self.fail_pr:
                return {"exit": 1, "stdout": b"", "stderr": b"gh: auth", "timeout": False}
            return {"exit": 0, "stdout": json.dumps(self.prs).encode(), "stderr": b"",
                    "timeout": False}
        if argv[:2] == ["pr", "create"]:
            self.create_pr_calls.append(list(argv))
            if self.fail_create:
                return {"exit": 1, "stdout": b"", "stderr": b"gh: auth", "timeout": False}
            number = self.next_pr
            self.next_pr += 1
            self.prs.append({"number": number, "headRefOid": SHA, "state": "OPEN"})
            return {"exit": 0, "stdout": f"https://example.invalid/pull/{number}".encode(),
                    "stderr": b"", "timeout": False}
        if argv[:2] == ["issue", "view"]:
            self.issue_view_calls.append(list(argv))
            if self.fail_issue:
                return {"exit": 1, "stdout": b"", "stderr": b"gh: auth", "timeout": False}
            return {"exit": 0, "stdout": json.dumps({"state": self.issue_state}).encode(),
                    "stderr": b"", "timeout": False}
        return super().run(argv)


class FakeBundleGit:
    """The dispatcher's bundle git boundary fake: hand-off dirs, a canned
    imported tip, push, the slice-2 verdict read and the slice-3 publish
    re-check (`verify_detail`: None = the private copy passes)."""

    def __init__(self, tip=SHA, prepare_fail=False, import_detail=None, push_ok=True,
                 verdict=None, verdict_detail=None, verify_detail=None):
        self.calls = []
        self.tip = tip
        self.prepare_fail = prepare_fail
        self.import_detail = import_detail
        self.push_ok = push_ok
        self.verdict = verdict
        self.verdict_detail = verdict_detail
        self.verify_detail = verify_detail

    def handoff_path(self, repo, item_id):
        return f"/tmp/hh-workruns/handoff/item-{int(item_id)}"

    def reset_handoff(self, item_id, attempt, *, worker_user="hh-worker", worker_identity=None):
        pass

    def handoff_entries(self):
        return {}

    def cleanup_item_handoff(self, item_id, *, worker_identity):
        return 0

    def prepare(self, repo, item_id, *, complaint_text, worker_user):
        self.calls.append(("prepare", repo, item_id))
        return None if self.prepare_fail else self.handoff_path(repo, item_id)

    def read_verdict(self, repo, item_id, worker_user="", *, attempt):
        self.calls.append(("verdict", repo, item_id, attempt))
        if self.verdict_detail is not None:
            return None, self.verdict_detail
        if self.verdict is None:
            return None, "no-verdict"
        return dict(self.verdict), None

    def import_branch(self, repo, item_id, branch, worker_user="", *, attempt):
        self.calls.append(("import", repo, item_id, branch, worker_user))
        if self.import_detail is not None:
            return None, self.import_detail
        return self.tip, None

    def verify_scope(self, repo, tip):
        self.calls.append(("verify-scope", repo, tip))
        return self.verify_detail

    def push(self, repo, item_id, sha, branch):
        self.calls.append(("push", repo, item_id, sha, branch))
        return self.push_ok


class OkPreflight:
    def check(self, worker_user):
        return None


class FailPreflight:
    def check(self, worker_user):
        return "state-readable"


class ProbeRunner:
    """Serves canned exit codes per call (a None code or a listed index is a
    timeout); records every argv."""

    def __init__(self, exits=None, timeout_at=()):
        self.exits = list(exits or [])
        self.timeout_at = set(timeout_at)
        self.calls = []

    def run(self, argv, *, timeout, cancel=None):
        index = len(self.calls)
        self.calls.append([str(part) for part in argv])
        if index in self.timeout_at:
            return {"exit": 124, "stdout": b"", "stderr": b"", "timeout": True}
        exit_code = self.exits.pop(0) if self.exits else 0
        return {"exit": exit_code, "stdout": b"", "stderr": b"", "timeout": False}


def fake_worker_user(monkeypatch, *, uid=4242, home="/home/hh-worker", name="hh-worker"):
    """Make pwd.getpwnam answer for the fictional worker (tests never create users)."""
    monkeypatch.setattr(workrun.pwd, "getpwnam",
                        lambda user: SimpleNamespace(pw_uid=uid, pw_dir=home, pw_gid=os.getegid(),
                                                     pw_name=name))


def make_dispatcher(tmp_path, *, st=None, routes=None, launcher=None, gh=None, git=None,
                    preflight=None, poster=None, audit=None, now=None, replies=None, inbox=None):
    st = st or store_mod.Store(tmp_path / "state.db")
    if poster is None:
        class WorkPoster(FakePoster, DmPoster):
            def __init__(self):
                super().__init__()
                self.dms = []
                self.dm_posts = []

            def post(self, channel, text):
                self.dm_posts.append((channel, text))

        poster = WorkPoster()

    def fake_replies(channel, thread_ts, limit, cursor=None):
        return [{"ts": thread_ts, "user": "USTAFF1", "text": "Кнопка не работает"}], None

    dispatcher = workrun.WorkDispatcher(
        store=st, audit=audit or AuditSpy(), poster=poster, routes=routes or WORK_ROUTES,
        launcher=launcher or FakeLauncher(), gh=gh if gh is not None else FakeWorkGh(),
        git=git if git is not None else FakeBundleGit(),
        preflight=preflight or OkPreflight(),
        now=now or (lambda: 1000.0),
        replies=replies or fake_replies,
        bot_user=getattr(poster, "bot_user", ""),
        inbox=inbox,
    )
    return dispatcher, st, poster


def admitted_two(tmp_path):
    """Two admitted complaint threads (10.0 and 11.0) with open turns T1/T2."""
    eng, st, *_ = make_listener(tmp_path)
    for key, ts in (("E1", "10.0"), ("E2", "11.0")):
        event = {"type": "message", "channel": INTAKE, "channel_type": "channel",
                 "ts": ts, "user": "USTAFF1", "text": "баллы не начисли"}
        assert eng.handle_envelope(key, event) == "queued"
    st.pop_batch("loyalty-intake")
    st.open_turn("T1", "loyalty-intake", [list(CHANNEL_TARGET)], now="2026-11-22", authority="report")
    st.open_turn("T2", "loyalty-intake", [[INTAKE, "11.0", "USTAFF1"]], now="2026-11-22",
                 authority="report")
    return st


def ticket_for(st, gh, turn, thread_ts, repo=REPO):
    argv = ["create", "--repo", repo]
    return sayd.handle_ticket(st, gh, ROUTES, turn, {"turn_id": turn, "ticket_argv": argv})


# --- enqueue: one item per created ticket, dark default, R4-3 ----------------

def test_given_created_ticket_when_repo_in_work_then_exactly_one_queued_item(tmp_path):
    st = admitted_store(tmp_path)
    gh = FakeGh()
    assert create(st, gh)["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    assert row is not None
    assert (row["state"], row["repo"], row["issue"], row["cls"], row["attempts"]) == \
        ("queued", REPO, 101, "money", 0)
    assert row["branch"] is None and row["reason"] is None
    # a repeated settle of the same created ticket (reconcile/redelivery) is a no-op
    sayd._maybe_enqueue_work(st, ROUTES, None, {"channel": INTAKE, "thread_ts": "10.0",
                                                "repo": REPO, "cls": "money"})
    assert st._db.execute("SELECT COUNT(*) FROM work_items").fetchone()[0] == 1


def test_given_repo_not_in_work_or_empty_list_when_created_then_nothing_enqueued(tmp_path):
    st = admitted_store(tmp_path)
    st.claim_ticket(INTAKE, "10.0", REPO, "money", now=1)
    st.ticket_creating(INTAKE, "10.0", now=2)
    assert st.ticket_created(INTAKE, "10.0", 101, now=3)
    for routes in ({"work": {"repos": []}}, {"work": {"repos": [DEMO_REPO]}}, {}):
        sayd._maybe_enqueue_work(st, routes, None,
                                 {"channel": INTAKE, "thread_ts": "10.0", "repo": REPO,
                                  "cls": "money"})
    assert st.work_item(INTAKE, "10.0") is None  # dark default: no item at all


def test_given_limited_human_author_and_money_class_when_created_then_enqueued(tmp_path):
    # R4-3: the class never gates STARTING work — a limited author's money
    # complaint gets its work item like any other.
    st = admitted_store(tmp_path)  # USTAFF1 is limited, the text classifies as money
    assert st.admission_provenance(INTAKE, "10.0")["role"] == "limited"
    assert create(st, FakeGh())["ok"] is True
    assert st.work_item(INTAKE, "10.0")["state"] == "queued"


def test_given_connector_or_missing_provenance_when_enqueued_then_refused(tmp_path):
    st = admitted_store(tmp_path)
    st.claim_ticket(INTAKE, "10.0", REPO, "money", now=1)
    st.ticket_creating(INTAKE, "10.0", now=2)
    assert st.ticket_created(INTAKE, "10.0", 55, now=3)
    st._db.execute("UPDATE admission_provenance SET has_bot_id = 1"
                   " WHERE channel = ? AND ts = ?", (INTAKE, "10.0"))
    st._db.commit()
    sayd._maybe_enqueue_work(st, ROUTES, None, {"channel": INTAKE, "thread_ts": "10.0",
                                                "repo": REPO, "cls": "money"})
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["issue"]) == ("refused", "provenance", 55)


def test_given_reconcile_adoption_when_ticket_created_then_work_item_enqueued(tmp_path):
    # the restart path (adoption) reaches `created` too and enqueues the same way
    st = admitted_store(tmp_path)
    st.claim_ticket(INTAKE, "10.0", REPO, "money", now=1)
    assert st.ticket_creating(INTAKE, "10.0", now=2)
    gh = FakeGh(issues=[{"number": 42, "body": MARKER}])
    sayd.reconcile_tickets(st, gh, ROUTES)
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["issue"]) == ("queued", 42)


# --- provenance re-check at RUN ---------------------------------------------

@pytest.mark.parametrize("mutation", ["delete", "connector"])
def test_given_provenance_broken_at_run_when_claimed_then_refused_without_launch(tmp_path, mutation):
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    if mutation == "delete":
        st._db.execute("DELETE FROM admission_provenance WHERE channel = ? AND ts = ?",
                       (INTAKE, "10.0"))
    else:
        st._db.execute("UPDATE admission_provenance SET has_app_id = 1"
                       " WHERE channel = ? AND ts = ?", (INTAKE, "10.0"))
    st._db.commit()
    launcher, spy = FakeLauncher(), AuditSpy()
    dispatcher, st2, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher, audit=spy)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("refused", "provenance")
    assert launcher.calls == []  # nothing was launched
    assert any(kind == "work-refused" and fields.get("reason") == "provenance"
               for kind, fields in spy.records)


# --- one working item at a time ----------------------------------------------

def test_given_two_queued_items_when_dispatching_then_one_working_at_a_time(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_two(tmp_path)
    gh = FakeWorkGh(prs=[{"number": 7, "headRefOid": SHA}])
    assert ticket_for(st, gh, "T1", "10.0")["ok"] is True
    assert ticket_for(st, gh, "T2", "11.0")["ok"] is True

    class SnapshotLauncher(FakeLauncher):
        def __init__(self, store):
            super().__init__()
            self.store = store
            self.snapshots = []

        def run_turn(self, **kwargs):
            self.snapshots.append(len(self.store.working_work_items()))
            return super().run_turn(**kwargs)

    launcher = SnapshotLauncher(st)
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh)
    assert dispatcher.run_once() is True
    assert launcher.snapshots == [1]  # only its own row is working
    assert st.work_item(INTAKE, "10.0")["state"] == "proposed"
    assert st.work_item(INTAKE, "11.0")["state"] == "queued"
    assert dispatcher.run_once() is True
    assert launcher.snapshots == [1, 1]
    assert st.work_item(INTAKE, "11.0")["state"] == "proposed"


def test_store_level_single_working_slot(tmp_path):
    st = store_mod.Store(tmp_path / "state.db")
    assert st.enqueue_work_item(INTAKE, "10.0", REPO, 1, "money", now=1) == "queued"
    assert st.enqueue_work_item(INTAKE, "11.0", REPO, 2, "safe", now=2) == "queued"
    assert st.claim_work_run(1, "hh/work-1", now=3) is True
    # while one row is working nothing else is handed out or claimable
    assert st.next_queued_work_item() is None
    assert st.claim_work_run(2, "hh/work-2", now=4) is False
    assert st.work_item_by_id(1)["attempts"] == 1
    assert st.work_item_by_id(2)["state"] == "queued"
    # idempotent enqueue on an existing row: one row, its CURRENT state returned
    assert st.enqueue_work_item(INTAKE, "10.0", REPO, 1, "money", now=5) == "working"
    assert st._db.execute("SELECT COUNT(*) FROM work_items").fetchone()[0] == 2


# --- the successful run: the DISPATCHER pushes and opens the PR ------------



def test_given_launch_when_claim_then_deadline_before_launch_built_after_import(tmp_path, monkeypatch):
    # round 3 (findings 3+4): the claim persists turn_deadline BEFORE the
    # launch; the `built` marker lands only after the hardened import
    # accepted the bundle — a crash can never re-run a built item.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True

    class SnapshotLauncher(FakeLauncher):
        seen = []

        def run_turn(self, **kwargs):
            row = st.work_item(INTAKE, "10.0")
            self.seen.append((row["state"], row["turn_deadline"], row["built_at"]))
            return super().run_turn(**kwargs)

    class SnapshotGit(FakeBundleGit):
        seen = []

        def import_branch(self, repo, item_id, branch, worker_user="", *, attempt):
            row = st.work_item(INTAKE, "10.0")
            self.seen.append((row["state"], row["built_at"]))
            return super().import_branch(repo, item_id, branch, worker_user, attempt=attempt)

    launcher = SnapshotLauncher()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               gh=FakeWorkGh(prs=[]), git=SnapshotGit(tip=SHA))
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    ((state, deadline, built_at),) = launcher.seen
    assert state == "working"                     # claimed before the launch
    assert deadline is not None and deadline > 1000.0  # the deadline is durable too
    assert built_at is None                        # NOT built while the turn runs
    ((state2, built_at2),) = SnapshotGit.seen
    assert state2 == "working" and built_at2 is None  # import runs before the marker
    assert row["built_at"] is not None             # the built marker after the import
    assert row["job"] is None                      # no job label anymore (uid identity)
    assert row["push_attempts"] == 0


def test_given_existing_pr_when_publishing_then_adopted_no_push_no_create(tmp_path, monkeypatch):
    # R2 fix 1 adopt-before-create: one existing PR (any state) is recorded,
    # never pushed over, never duplicated.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    gh = FakeWorkGh(prs=[{"number": 7, "headRefOid": SHA}])
    git = FakeBundleGit()
    poster = FakePoster()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, gh=gh, git=git, poster=poster)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["pr"], row["candidate_sha"]) == ("proposed", 7, SHA)
    assert gh.create_pr_calls == []
    assert not any(call[0] == "push" for call in git.calls)


def test_given_turn_ok_when_no_bundle_then_retry_once_then_failed(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher, poster = FakeLauncher(), FakePoster()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               gh=FakeWorkGh(prs=[]),
                                               git=FakeBundleGit(import_detail="no-bundle"),
                                               poster=poster)
    dispatcher.run_once()
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"], row["reason"]) == ("queued", 1, "no-bundle")
    assert poster.posts == []  # a retry owes no message
    dispatcher.run_once()
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"]) == ("failed", 2)
    assert len(poster.posts) == 1


def test_given_prepare_failure_when_claimed_then_retry_once_then_failed(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    poster = FakePoster()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st,
                                               git=FakeBundleGit(prepare_fail=True),
                                               gh=FakeWorkGh(), poster=poster)
    dispatcher.run_once()
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"], row["reason"]) == ("queued", 1, "prepare")
    assert poster.posts == []


def test_given_turn_raises_twice_when_dispatched_then_failed_one_message_no_exception_text(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher = FakeLauncher(raise_exc=RuntimeError("boom-secret"))
    poster = FakePoster()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher, poster=poster)
    dispatcher.run_once()
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"], row["reason"]) == ("queued", 1, "work-turn")
    assert poster.posts == []  # a retry owes no message
    dispatcher.run_once()
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["attempts"], row["reason"]) == ("failed", 2, "work-turn")
    (post,) = poster.posts
    assert post[0] == INTAKE and post[1] == "10.0"
    assert f"<@{OWNER}>" not in post[2]
    assert workrun.STAFF_FAILURE_TEXT in post[2]
    assert "boom-secret" not in post[2] and "RuntimeError" not in post[2]
    assert _poster.private == []  # the failed result rides the owner digest, no DM
    (digest,) = [i for i in st.watch_queue_items() if i["ts"] == "10.0-failed"]
    assert (digest["channel"], digest["route"], digest["urgency"]) == (INTAKE, "owner", "today")
    assert "issue #101" in digest["summary"] and "<@" not in digest["summary"]


# --- restart reconcile of crash-left working rows (R2 fix 3) -----------------

def test_given_crash_after_working_when_pr_exists_then_proposed_no_second_run(tmp_path):
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    branch = f"hh/work-{row['id']}"
    assert st.claim_work_run(row["id"], branch, now=10.0, turn_deadline=2000.0)
    launcher, poster = FakeLauncher(), FakePoster()
    gh = FakeWorkGh(prs=[{"number": 9, "headRefOid": "b" * 40}])
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher, gh=gh,
                                               poster=poster)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["pr"], fresh["candidate_sha"]) == ("proposed", 9, "b" * 40)
    assert launcher.calls == []  # never a second run
    assert len(poster.posts) == 1 and poster.posts[0][2] == workrun.STAFF_PROPOSED_TEXT


def test_given_crash_after_working_when_no_pr_no_bundle_then_attempt_counted_requeue_or_fail(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    assert st.claim_work_run(row["id"], f"hh/work-{row['id']}", now=10.0, turn_deadline=2000.0)
    poster = FakePoster()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, gh=FakeWorkGh(prs=[]),
                                               git=FakeBundleGit(import_detail="no-bundle"),
                                               poster=poster)
    dispatcher.reconcile()
    after = st.work_item(INTAKE, "10.0")
    assert (after["state"], after["attempts"]) == ("queued", 1)  # requeue, no message
    assert poster.posts == []
    # the retry runs once more; with still no bundle the item fails with ONE message
    dispatcher.run_once()
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["attempts"]) == ("failed", 2)
    assert len(poster.posts) == 1


@pytest.mark.parametrize("alive", ["alive", "unknown"])
def test_given_crash_while_turn_running_when_reconciled_then_waits_no_relaunch(tmp_path, alive):
    # round 3 finding 3: the job identity is the worker uid — a live (or
    # unprovable) worker process means the turn still runs: WAIT, never a
    # relaunch, never a counted attempt.
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    assert st.claim_work_run(row["id"], f"hh/work-{row['id']}", now=10.0,
                            turn_deadline=10.0 + workrun.WORK_TURN_TIMEOUT_S)
    launcher, git, spy = FakeLauncher(alive=alive), FakeBundleGit(), AuditSpy()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher, git=git,
                                               gh=FakeWorkGh(prs=[]), audit=spy)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["attempts"]) == ("working", 1)
    assert launcher.calls == [] and git.calls == []
    assert any(kind == "work-reconcile-wait" and fields.get("status") == alive
               for kind, fields in spy.records)


def test_given_crash_dead_worker_with_bundle_when_reconciled_then_built_and_published(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    # the worker died after finishing: the validated bundle proves the work —
    # mark built, publish, never rerun.
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    assert st.claim_work_run(row["id"], f"hh/work-{row['id']}", now=10.0, turn_deadline=2000.0)
    launcher, git = FakeLauncher(alive="none"), FakeBundleGit(tip=SHA)
    gh = FakeWorkGh(prs=[])
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher, git=git, gh=gh)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "proposed" and fresh["pr"] == 7
    assert fresh["built_at"] is not None
    assert launcher.calls == []  # never a second run
    assert ("push", REPO, fresh["id"], SHA, f"hh/work-{fresh['id']}") in git.calls
    assert gh.create_pr_calls


def test_given_built_item_when_publish_keeps_failing_then_bounded_then_failed(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    # after `built` only the idempotent push/PR steps retry, bounded; the
    # turn itself is never re-run.
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    assert st.claim_work_run(row["id"], f"hh/work-{row['id']}", now=10.0, turn_deadline=2000.0)
    assert st.mark_work_built(row["id"], sha=SHA, now=11.0)
    launcher, poster = FakeLauncher(), FakePoster()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               gh=FakeWorkGh(fail_pr=True),
                                               git=FakeBundleGit(tip=SHA),
                                               poster=poster)
    for _ in range(workrun.MAX_PUBLISH_ATTEMPTS - 1):
        dispatcher.reconcile()
        assert st.work_item(INTAKE, "10.0")["state"] == "working"  # bounded defers
    dispatcher.reconcile()
    final = st.work_item(INTAKE, "10.0")
    assert (final["state"], final["reason"], final["push_attempts"]) == \
        ("failed", "pr-lookup", workrun.MAX_PUBLISH_ATTEMPTS)
    assert len(poster.posts) == 1
    assert launcher.calls == []


def test_given_crash_and_ambiguous_prs_when_reconciled_then_failed(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    assert st.claim_work_run(row["id"], f"hh/work-{row['id']}", now=10.0, turn_deadline=2000.0)
    poster = FakePoster()
    gh = FakeWorkGh(prs=[{"number": 1, "headRefOid": SHA}, {"number": 2, "headRefOid": SHA}])
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, gh=gh, poster=poster)
    dispatcher.reconcile()
    final = st.work_item(INTAKE, "10.0")
    # terminal regardless of attempts: a rerun would only add more PRs
    assert (final["state"], final["reason"], final["attempts"]) == ("failed", "pr-ambiguous", 1)
    assert len(poster.posts) == 1
    assert dispatcher.run_once() is False  # nothing queued: the slot is free again


# --- isolation preflight: fail closed, one message per outage -----------------

def test_given_preflight_failure_when_item_queued_then_no_launch_one_message_per_outage(tmp_path):
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    launcher, poster, spy = FakeLauncher(), FakePoster(), AuditSpy()
    class Box:
        records = []
        def submit(self, key, title, body):
            Box.records.append((key, title, list(body)))
            return True

    box = Box()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               preflight=FailPreflight(), poster=poster,
                                               audit=spy, inbox=box)
    for _ in range(3):  # several ticks of the same outage
        assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("queued", "isolation-missing", 0)
    assert launcher.calls == []
    assert poster.posts == []  # owner complaints 13.12.2026: never into the staff thread
    assert len(Box.records) == 1  # ONE inbox record per outage, not per tick
    text = Box.records[0][2][0]
    assert "изоляц" in text.casefold() and OWNER not in text
    assert [k for k, _ in spy.records].count("work-isolation") == 1


def test_dispatcher_missing_worker_user_stays_queued_no_escape(tmp_path):
    routes = {
        **WORK_ROUTES,
        "work": {**WORK_ROUTES["work"], "worker_user": "no-such-hh-user-xyz"},
    }
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    protected = workrun.protected_paths(
        state_db=tmp_path / "state.db",
        socket_dir=tmp_path / "runtime",
        home=tmp_path,
    )
    preflight = workrun.Preflight(ProbeRunner(), protected=protected)
    launcher = FakeLauncher()
    spy = AuditSpy()
    dispatcher, _st, _poster = make_dispatcher(
        tmp_path, st=st, routes=routes, launcher=launcher, preflight=preflight, audit=spy,
    )
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"], row["attempts"]) == ("queued", "isolation-missing", 0)
    assert launcher.calls == []
    isolation = [r for r in spy.records if r[0] == "work-isolation"]
    assert len(isolation) == 1
    assert isolation[0][1]["detail"] == "worker-user-missing"


def test_listener_main_creates_handoff_dirs_without_prepare_root():
    source = Path(listener.__file__).read_text(encoding="utf-8")
    handoff = source.index("handoff_root = work_handoff_root")
    dispatcher = source.index("dispatcher = workrun.WorkDispatcher", handoff)
    block = source[handoff:dispatcher]
    assert "prepare_root" not in block
    assert "handoff_root.mkdir" in block


def test_preflight_fail_closed_on_config_shapes(tmp_path, monkeypatch):
    # round 3 finding 2 (config shapes): unset/missing/same-uid user is never
    # even probed — the dark default and the two identity refusals.
    state_db = tmp_path / "state.db"
    socket_dir = tmp_path / "runtime"
    protected = workrun.protected_paths(state_db=state_db, socket_dir=socket_dir, home=tmp_path)
    assert [label for label, _path in protected] == \
        ["state-db", "state-dir", "config-hh", "ssh", "hw-secrets", "claude-config", "socket-dir"]
    preflight = workrun.Preflight(ProbeRunner(), protected=protected)
    assert preflight.check("") == "worker-user-unset"
    assert preflight.check("no-such-hh-user-xyz") == "worker-user-missing"
    current = pwd.getpwuid(os.getuid()).pw_name
    assert preflight.check(current) == "worker-user-same-uid"

    # and with a fictional user, the exact-marker protocol decides (the
    # deep cases live in tests/test_hh_workrun_r3.py)
    fake_worker_user(monkeypatch)
    marker = workrun.Preflight(MarkerProbeRunner(), protected=protected)
    assert marker.check("hh-worker") is None


class MarkerProbeRunner:
    """Serves the exact marker answers: id → the fictional uid, then rc=0
    for the control and rc=1 for every protected path."""

    def __init__(self):
        self.calls = []

    def run(self, argv, *, timeout, cancel=None, env=None, stdin=None, output_limit=None):
        self.calls.append([str(part) for part in argv])
        if "/usr/bin/id" in argv:
            return {"exit": 0, "stdout": b"4242\n", "stderr": b"", "timeout": False}
        return {"exit": 0, "stdout": b"rc=0\n" if argv[-1] == "/bin/sh" else b"rc=1\n",
                "stderr": b"", "timeout": False}


def test_sudo_launcher_composes_argv_without_shell(tmp_path):
    runner = ProbeRunner()
    launcher = workrun.SudoWorkerLauncher(runner=runner)
    cancel = threading.Event()
    handoff = "/tmp/hh-workruns/handoff/item-1"
    launcher.run_turn(worker_user="hh-worker", home="/home/hh-worker", workdir=handoff,
                      argv=["claude", "-p", "prompt"], env={"B": "2", "A": "1"},
                      timeout=workrun.WORK_TURN_TIMEOUT_S, cancel=cancel)
    (call,) = runner.calls
    assert call[:8] == ["sudo", "-n", "-H", "-u", "hh-worker", "/usr/bin/env",
                        "-C", handoff]
    assert call[8:10] == ["A=1", "B=2"]  # env as sorted explicit argv words
    assert call[10:] == ["claude", "-p", "prompt"]
    assert all(isinstance(part, str) for part in call)


# --- R2 fix 5: the enqueue rides the ticket_created transaction + sweep -----

def test_given_ticket_created_when_work_row_written_in_same_transaction_then_no_post_hoc_call(tmp_path, monkeypatch):
    # The pre-fix crash window: the enqueue used to run AFTER the created
    # commit. Now it rides the SAME transaction, so nothing can fall between
    # — proven by failing hard if the post-hoc path is ever taken.
    st = admitted_store(tmp_path)

    def boom(*args, **kwargs):
        pytest.fail("the enqueue must ride the ticket_created transaction")

    monkeypatch.setattr(sayd, "_maybe_enqueue_work", boom)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    assert row is not None and (row["state"], row["issue"]) == ("queued", 101)


def test_given_crash_before_enqueue_when_swept_then_exactly_one_item(tmp_path):
    # The pre-fix crash shape: `created` committed without a work item (a
    # direct ticket_created with no work kw) — the sweep adopts it ONCE.
    st = admitted_store(tmp_path)
    st.claim_ticket(INTAKE, "10.0", REPO, "money", now=1)
    st.ticket_creating(INTAKE, "10.0", now=2)
    assert st.ticket_created(INTAKE, "10.0", 101, now=3)
    assert st.work_item(INTAKE, "10.0") is None  # the orphan the sweep must see
    assert sayd.sweep_work_orphans(st, WORK_ROUTES) == 1
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["issue"], row["repo"], row["cls"]) == ("queued", 101, REPO, "money")
    assert sayd.sweep_work_orphans(st, WORK_ROUTES) == 0  # idempotent
    assert st._db.execute("SELECT COUNT(*) FROM work_items").fetchone()[0] == 1


def test_given_orphan_with_broken_provenance_when_swept_then_refused_not_dropped(tmp_path):
    st = admitted_store(tmp_path)
    st.claim_ticket(INTAKE, "10.0", REPO, "money", now=1)
    st.ticket_creating(INTAKE, "10.0", now=2)
    assert st.ticket_created(INTAKE, "10.0", 101, now=3)
    st._db.execute("DELETE FROM admission_provenance WHERE channel = ? AND ts = ?",
                   (INTAKE, "10.0"))
    st._db.commit()
    assert sayd.sweep_work_orphans(st, WORK_ROUTES) == 1
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("refused", "provenance")


# --- R2 fix 6: the work busy window is the dispatcher's OWN column ----------

def test_work_busy_column_is_separate_from_the_regular_turn_window(tmp_path):
    st = store_mod.Store(tmp_path / "state.db")
    st.set_busy_until(now=10.0, until=1000.0)
    st.set_work_busy_until(now=11.0, until=2000.0)
    st.record_heartbeat(now=12.0)  # a mid-turn beat clears NEITHER window
    row = st._db.execute("SELECT busy_until, work_busy_until FROM heartbeat").fetchone()
    assert row == (1000.0, 2000.0)
    st.beat_and_clear_busy(now=13.0)  # the regular turn's end clears only its own
    row = st._db.execute("SELECT busy_until, work_busy_until FROM heartbeat").fetchone()
    assert row == (None, 2000.0)
    st.beat_and_clear_work_busy(now=14.0)
    row = st._db.execute("SELECT busy_until, work_busy_until FROM heartbeat").fetchone()
    assert row == (None, None)


def test_read_beat_carries_the_work_window(tmp_path):
    st = store_mod.Store(tmp_path / "state.db")
    st.set_work_busy_until(now=5.0, until=50.0)
    beat = watchdog.read_beat(tmp_path / "state.db")
    assert isinstance(beat, watchdog.Beat)
    assert (beat.work_busy_until, beat.busy_until) == (50.0, None)


# --- R2 fix 3: job/built/push_attempts columns -------------------------------

def test_work_items_columns_built_deadline_push_attempts(tmp_path):
    st = store_mod.Store(tmp_path / "state.db")
    assert st.enqueue_work_item(INTAKE, "10.0", REPO, 1, "money", now=1) == "queued"
    assert st.claim_work_run(1, "hh/work-1", now=2, turn_deadline=123.0) is True
    row = st.work_item_by_id(1)
    assert row["job"] is None and row["turn_deadline"] == 123.0
    assert row["built_at"] is None and row["push_attempts"] == 0
    assert st.mark_work_built(1, sha="a" * 40, now=3) is True
    built = st.work_item_by_id(1)
    assert built["built_at"] == 3.0 and built["built_sha"] == "a" * 40
    assert st.note_publish_attempt(1, now=4) == 1
    assert st.note_publish_attempt(1, now=5) == 2


ROUND1_WORK_ITEMS = """CREATE TABLE work_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    channel       TEXT NOT NULL,
    thread_ts     TEXT NOT NULL,
    repo          TEXT NOT NULL,
    issue         INTEGER NOT NULL,
    cls           TEXT NOT NULL,
    state         TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    branch        TEXT,
    pr            INTEGER,
    candidate_sha TEXT,
    reason        TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    UNIQUE (channel, thread_ts)
)"""


def test_work_items_migration_adds_round3_columns(tmp_path):
    db = tmp_path / "state.db"
    conn = sqlite3.connect(db)
    conn.execute(ROUND1_WORK_ITEMS)
    conn.execute("INSERT INTO work_items (channel, thread_ts, repo, issue, cls, state, attempts,"
                 " created_at, updated_at) VALUES ('C1', '10.0', 'example/demo', 1, 'money',"
                 " 'working', 1, 1.0, 1.0)")
    conn.commit()
    conn.close()
    st = store_mod.Store(db)  # the additive migration runs at open
    row = st.work_item_by_id(1)
    assert row["job"] is None and row["built_at"] is None and row["push_attempts"] == 0
    assert row["turn_deadline"] is None                     # the round 3 column exists
    assert row["built_sha"] is None                          # the round 4 column exists
    assert st.mark_work_built(1, sha="a" * 40, now=2) is True  # the new columns are writable
    assert st.claim_work_run(1, "hh/work-1", now=3, turn_deadline=9.0) is False  # not queued


# --- config: one gate, ci-auto rejected at load ------------------------------

def write_routes(tmp_path, body):
    path = tmp_path / "routes.toml"
    path.write_text('[channels]\nC1 = "general"\n' + body, encoding="utf-8")
    return path


def test_given_ci_auto_gate_when_loaded_then_config_error(tmp_path):
    path = write_routes(tmp_path, '[work]\nrepos = ["alice/demo"]\ngate = "ci-auto"\n')
    with pytest.raises(ValueError, match="owner-merge"):
        routing.load_routes(path)


def test_given_owner_merge_or_missing_gate_when_loaded_then_ok(tmp_path):
    path = write_routes(tmp_path, '[work]\nrepos = ["alice/demo"]\ngate = "owner-merge"\n')
    routes = routing.load_routes(path)
    assert routing.work_gate(routes) == "owner-merge"
    path = write_routes(tmp_path, '[work]\nrepos = ["alice/demo"]\n')
    assert routing.work_gate(routing.load_routes(path)) == "owner-merge"
    assert routing.work_gate({}) == "owner-merge"  # hand-built dicts fail closed too


def test_given_worker_user_shapes_when_loaded_then_validated(tmp_path):
    for junk in ("Has Space", "UPPER", "-bad", "a;rm"):
        path = write_routes(tmp_path, f'[work]\nrepos = ["alice/demo"]\nworker_user = "{junk}"\n')
        with pytest.raises(ValueError, match="worker_user"):
            routing.load_routes(path)
    path = write_routes(
        tmp_path,
        '[work]\nrepos = ["alice/demo"]\nworker_user = "hh-support"\n'
        'claude_bin = "/usr/local/bin/example-claude"\n',
    )
    assert routing.work_worker_user(routing.load_routes(path)) == "hh-support"
    path = write_routes(tmp_path, '[work]\nrepos = ["alice/demo"]\nworker_user = ""\n')
    assert routing.work_worker_user(routing.load_routes(path)) == ""  # the dark default
    assert routing.work_worker_user({"work": {"worker_user": "root"}}) == "root"
    assert routing.work_worker_user({}) == ""


def test_shipped_routes_define_isolated_worker_shape():
    shipped = routing.load_routes(Path(routing.ROUTES_FILE))
    work = shipped["work"]
    assert isinstance(work.get("worker_user"), str) and work["worker_user"]
    assert isinstance(work.get("handoff_root"), str) and work["handoff_root"].startswith("/")
    assert isinstance(work.get("runtime_root"), str) and work["runtime_root"].startswith("/")
    assert isinstance(work.get("claude_bin"), str) and work["claude_bin"].startswith("/")
    assert routing.work_gate(shipped) == "owner-merge"


# --- contract: hook + allowlist agree; no merge anywhere ----------------------

def test_hook_and_allowlist_refuse_gh_pr_create_in_every_turn_kind():
    # R2 fix 1: the MODEL never writes to GitHub. `gh pr create` is denied at
    # both layers for every authority; the DISPATCHER (code) pushes the
    # branch and opens the PR. The round-1 denied shape stays denied.
    shapes = (
        f'gh pr create -R {REPO} --head hh/work-7 --title "короткое" --body "что сделано"',
        f'gh pr create -R {REPO} --head hh/work-7',
        f'gh pr create --repo {REPO} --base main --head hh/work-7 --title "t" --body "b"',
        'gh pr create -R Vostos007/hollywool-agents --title t',  # the restored round-1 shape
        f'gh pr create -R {DEMO_REPO} --head hh/work-7',          # repo outside [github] repos
        f'gh pr merge 7 -R {REPO}',                               # merge never exists
        f'gh pr close 7 -R {REPO}',                               # close neither
    )
    for authority in ("task", "report"):
        assert "Bash(gh pr create:*)" not in orchestrator.allowed_tools(authority)
        for shape in shapes:
            assert deny_hook.decide("Bash", {"command": shape}, authority) == "deny", (authority, shape)
    assert "gh" in deny_hook.BASH_FIRST_WORD["task"]  # read shapes still pass
    assert deny_hook.decide("Bash", {"command": f"gh pr view 7 -R {REPO}"}, "task") is None


def test_no_merge_command_anywhere_in_the_work_code():
    hh_dir = Path(workrun.__file__).resolve().parent
    for name in ("workrun.py", "sayd.py", "store.py", "listener.py", "orchestrator.py",
                 "deny_hook.py"):
        text = (hh_dir / name).read_text(encoding="utf-8")
        assert not re.search(r"\bpr\s+merge\b", text), name
    for tools in orchestrator.ALLOWED_TOOLS.values():
        assert not any("merge" in entry for entry in tools)




# --- thread lifecycle and the heartbeat window --------------------------------

def test_dispatcher_thread_stops_and_joins(tmp_path):
    dispatcher, _st, _poster = make_dispatcher(tmp_path)
    dispatcher.start()
    thread = dispatcher._thread
    assert thread is not None and thread.is_alive()
    dispatcher.stop(timeout=5.0)
    assert not thread.is_alive()
    dispatcher.stop()  # idempotent


def test_listener_main_wires_dispatcher_start_and_stop_on_every_path():
    source = Path(listener.__file__).read_text(encoding="utf-8")
    start = source.index("dispatcher.start()")
    stop = source.index("dispatcher.stop()", start)
    release = source.index("lock.release", stop)
    assert start < stop < release  # stopped in the finally before the lock goes


def test_work_turn_publishes_own_window_and_never_wipes_a_regular_turn(tmp_path, monkeypatch):
    # R2 fix 6: the work turn publishes its OWN work_busy_until; an ACTIVE
    # regular turn's busy_until survives the whole work turn untouched, and
    # the mid-turn beat is accepted.
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    db_path = tmp_path / "state.db"

    class BusyProbeLauncher(FakeLauncher):
        snapshot = None

        def run_turn(self, **kwargs):
            st.record_heartbeat(now=1001.0)  # the processor loop's beat still works
            self.snapshot = watchdog.read_beat(db_path)
            return super().run_turn(**kwargs)

    launcher = BusyProbeLauncher()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               gh=FakeWorkGh(prs=[{"number": 7,
                                                                   "headRefOid": SHA}]))
    st.set_busy_until(now=999.0, until=2500.0)  # an ACTIVE regular model turn
    assert dispatcher.run_once() is True
    during = launcher.snapshot
    assert during.work_busy_until == 1000.0 + workrun.WORK_BUSY_WINDOW_S  # the own window
    assert during.busy_until == 2500.0      # the regular window SURVIVED the work turn
    assert during.beat_at == 1001.0         # the mid-turn beat was accepted, not blocked
    after = watchdog.read_beat(db_path)
    assert after.work_busy_until is None    # closed with a fresh beat at turn end
    assert after.busy_until == 2500.0       # and the regular window is still intact


# --- R2 fix 4: stop keeps the thread, cancels the turn, listener exits loud ----

def test_given_blocked_turn_when_stop_then_thread_joined_ref_kept_row_working(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    entered = threading.Event()

    class BlockingLauncher(FakeLauncher):
        def run_turn(self, *, cancel=None, **kwargs):
            entered.set()
            if cancel is not None:
                cancel.wait(timeout=30.0)  # the turn runs until the dispatcher stops
            return {"exit": 1, "stdout": b"", "stderr": b"", "timeout": False}

    launcher = BlockingLauncher()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               gh=FakeWorkGh(), git=FakeBundleGit(tip=SHA))
    dispatcher.start()
    assert entered.wait(10.0)
    live = dispatcher._thread
    assert live is not None and live.is_alive()
    dispatcher.stop(timeout=10.0)
    assert not live.is_alive()            # the cancel killed the turn, the thread joined
    assert dispatcher._thread is live      # the ref is never dropped while alive
    row = st.work_item(INTAKE, "10.0")
    assert row["state"] == "working" and row["turn_deadline"]  # interrupted ≠ failed
    assert launcher.kill_calls == [4242]  # the checked UID was swept on the way out


def test_command_runner_cancels_the_inflight_child_quickly():
    runner = workrun.CommandRunner()
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    started = time.monotonic()
    result = runner.run(["sleep", "30"], timeout=30.0, cancel=cancel)
    assert time.monotonic() - started < 10.0
    assert result["timeout"] is False and result["exit"] != 0


def test_command_runner_deadline_is_a_timeout_not_a_hang():
    runner = workrun.CommandRunner()
    result = runner.run(["sleep", "5"], timeout=0.5)
    assert result["timeout"] is True and result["exit"] == 124


def test_command_runner_passes_stdin_only_once_on_timeout():
    runner = workrun.CommandRunner()
    payload = b"stdin-once\n"
    result = runner.run(
        [sys.executable, "-c", "import sys, time; sys.stdin.read(); time.sleep(2)"],
        timeout=0.15,
        stdin=payload,
    )
    assert result["timeout"] is True and result["exit"] == 124


_ECHO_STDIN = (
    "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stdout.buffer.flush()"
)


def test_command_runner_child_receives_stdin_fast_and_slow():
    runner = workrun.CommandRunner()
    payload = b"hh-stdin-bytes\x00\xff\n"
    argv = [sys.executable, "-c", _ECHO_STDIN]
    fast = runner.run(argv, timeout=2.0, stdin=payload)
    assert fast["timeout"] is False and fast["exit"] == 0
    assert fast["stdout"] == payload
    slow = runner.run(
        [sys.executable, "-c", "import sys, time; "
         "sys.stdout.buffer.write(sys.stdin.buffer.read()); "
         "sys.stdout.buffer.flush(); time.sleep(0.35)"],
        timeout=2.0,
        stdin=payload,
    )
    assert slow["timeout"] is False and slow["exit"] == 0
    assert slow["stdout"] == payload


def test_command_runner_runtime_hook_probe_stdin_allow_and_deny(tmp_path):
    from tools.hh import deny_hook

    source = Path(__file__).resolve().parents[1]
    handoff = tmp_path / "item-1"
    (handoff / "out" / "1" / "repo").mkdir(parents=True)
    hook = source / "tools" / "hh" / "deny_hook.py"
    runtime = workrun.RuntimeExpectations(
        hook_path=hook, handoff_root=handoff, python=sys.executable,
    )
    sudo_head = ["sudo", "-n", "-H", "-u", "hh-worker"]
    probe_argv = workrun.work_hook_probe_argv(sudo_head, runtime)
    hook_argv = probe_argv[len(sudo_head):]
    env = {**os.environ, "PYTHONPATH": str(source)}
    runner = workrun.CommandRunner()

    allow = runner.run(
        hook_argv,
        timeout=workrun.PROBE_TIMEOUT_S,
        stdin=workrun.RUNTIME_HOOK_ALLOW_STDIN.encode(),
        env=env,
    )
    assert allow["timeout"] is False and allow["exit"] == 0
    assert allow["stdout"] == b"{}\n"

    deny = runner.run(
        hook_argv,
        timeout=workrun.PROBE_TIMEOUT_S,
        stdin=workrun.RUNTIME_HOOK_DENY_STDIN.encode(),
        env=env,
    )
    expected_deny = deny_hook.deny_decision().encode() + b"\n"
    assert deny["timeout"] is False and deny["exit"] == 0
    assert deny["stdout"] == expected_deny


def test_listener_main_exits_nonzero_rather_than_releasing_lock_over_a_live_dispatcher():
    # R2 fix 4: main may not return (or release the lock) while the dispatcher
    # thread is alive — it exits non-zero and lets process exit release it.
    source = Path(listener.__file__).read_text(encoding="utf-8")
    stop = source.index("dispatcher.stop()", source.index("dispatcher.start()"))
    guard = source.index("dispatcher.thread_alive()", stop)
    release = source.index("lock.release", guard)
    assert "SystemExit" in source[guard:release]
    assert stop < guard < release


# --- run-time provenance: the stored class is compared too (R2 fix 6) --------

def test_given_class_conflict_between_item_and_provenance_when_run_then_refused(tmp_path):
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True  # the item's class is money
    st._db.execute("UPDATE admission_provenance SET cls = 'safe' WHERE channel = ? AND ts = ?",
                   (INTAKE, "10.0"))
    st._db.commit()
    launcher = FakeLauncher()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher)
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("refused", "provenance")
    assert launcher.calls == []


# --- the sweep rides every dispatcher tick (R2 fix 5) ------------------------

def test_given_orphan_ticket_when_dispatcher_ticks_then_swept_and_held_by_outage(tmp_path):
    st = admitted_store(tmp_path)
    st.claim_ticket(INTAKE, "10.0", REPO, "money", now=1)
    st.ticket_creating(INTAKE, "10.0", now=2)
    assert st.ticket_created(INTAKE, "10.0", 101, now=3)  # the orphan, no work item
    launcher = FakeLauncher()
    dispatcher, _st, _poster = make_dispatcher(tmp_path, st=st, launcher=launcher,
                                               preflight=FailPreflight())
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert row is not None and row["state"] == "queued"
    assert row["reason"] == "isolation-missing"  # swept in, then held by the outage
    assert launcher.calls == []
