"""Publish control slice 1: stop valve, draft PRs, repo re-check, closed/merged PR."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)

import sqlite3

from tests.test_hh_listener import OWNER, FakePoster, make_listener
from tests.test_hh_ticket import FakeGh, INTAKE, admitted_store, create
from tests.test_hh_workrun import (
    FakeBundleGit,
    FakeLauncher,
    FakeWorkGh,
    SHA,
    WORK_ROUTES,
    fake_worker_user,
    make_dispatcher,
)
from tools.hh import commands, store as store_mod, workrun

SVETLANA = _HH_APPROVER
STAFF = "U12345678"


def dm_event(*, user=OWNER, text="ходы стоп", ts="1.0", thread_ts=None):
    event = {"type": "message", "channel": "DOWNER", "channel_type": "im",
             "ts": ts, "user": user, "text": text}
    if thread_ts is not None:
        event["thread_ts"] = thread_ts
    return event


def test_stop_blocks_claim_without_spending_attempt(tmp_path):
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    assert row["attempts"] == 0
    st.set_work_runs_stopped(True, user_id=OWNER, now=1.0)
    assert st.claim_work_run(row["id"], f"hh/work-{row['id']}", now=2.0) is False
    assert st.work_item_by_id(row["id"])["attempts"] == 0
    st.set_work_runs_stopped(False, user_id=OWNER, now=3.0)
    assert st.claim_work_run(row["id"], f"hh/work-{row['id']}", now=4.0,
                             turn_deadline=100.0) is True
    assert st.work_item_by_id(row["id"])["attempts"] == 1


def test_race_stop_before_claim_in_transaction(tmp_path):
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    item_id, branch = row["id"], f"hh/work-{row['id']}"
    picked = st.next_queued_work_item()
    assert picked is not None
    st.set_work_runs_stopped(True, user_id=OWNER, now=5.0)
    assert st.claim_work_run(item_id, branch, now=6.0, turn_deadline=200.0) is False
    assert st.work_item_by_id(item_id)["state"] == "queued"


def test_built_item_not_published_until_resume(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    branch = f"hh/work-{row['id']}"
    assert st.claim_work_run(row["id"], branch, now=10.0, turn_deadline=2000.0)
    assert st.mark_work_built(row["id"], sha=SHA, now=11.0)
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(tip=SHA)
    dispatcher, st, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git)
    st.set_work_runs_stopped(True, user_id=OWNER, now=12.0)
    dispatcher.reconcile()
    assert gh.create_pr_calls == [] and not any(c[0] == "push" for c in git.calls)
    st.set_work_runs_stopped(False, user_id=OWNER, now=13.0)
    dispatcher.reconcile()
    row = st.work_item(INTAKE, "10.0")
    assert row["state"] == "proposed"
    assert len(gh.create_pr_calls) == 1
    assert len([c for c in git.calls if c[0] == "push"]) == 1


def test_work_control_dm_by_owner_and_stranger_ignored(tmp_path):
    eng, st, poster, runner, spy = make_listener(tmp_path)
    assert eng.handle_envelope("E1", dm_event(text="ходы стоп")) == "work-runs-control"
    assert st.work_runs_stopped() is True
    assert poster.posts[-1][2] == commands.WORK_RUNS_STOP_REPLY
    assert st.work_runs_control_log_len() == 1
    assert eng.handle_envelope("E1", dm_event(text="ходы стоп")) == "duplicate"
    assert st.work_runs_control_log_len() == 1
    assert eng.handle_envelope("E2", dm_event(user=STAFF, text="ходы пуск", ts="2.0")) != "work-runs-control"
    assert st.work_runs_stopped() is True
    assert eng.handle_envelope("E3", dm_event(user=SVETLANA, text="ходы пуск", ts="3.0")) == "work-runs-control"
    assert st.work_runs_stopped() is False
    assert any(kind == "work-runs-control" for kind, _ in spy.records)


def test_work_control_ignored_in_dm_thread(tmp_path):
    eng, st, poster, runner, _ = make_listener(tmp_path)
    event = dm_event(text="ходы стоп", ts="10.0", thread_ts="9.0")
    decision = eng.handle_envelope("E1", event)
    assert decision != "work-runs-control"
    assert not st.work_runs_stopped()


def test_status_shows_work_runs_flag(tmp_path):
    eng, st, poster, runner, _ = make_listener(tmp_path)
    st.set_work_runs_stopped(True, user_id=OWNER, now=1.0)
    eng.handle_envelope("ES", dm_event(text="статус", ts="2.0"))
    assert "Рабочие ходы: остановлены" in poster.posts[-1][2]
    assert runner.calls == []


def test_pr_create_uses_draft_flag(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    gh = FakeWorkGh(prs=[])
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=FakeBundleGit(tip=SHA))
    assert dispatcher.run_once() is True
    assert "--draft" in gh.create_pr_calls[0]


def test_repo_removed_from_allowlist_refused_no_gh(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    routes = {**WORK_ROUTES, "work": {**WORK_ROUTES["work"], "repos": []}}
    gh = FakeWorkGh(prs=[])
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, routes=routes, gh=gh,
                                     git=FakeBundleGit(tip=SHA))
    assert dispatcher.run_once() is True
    row = st.work_item(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("refused", "repo-not-allowed")
    assert gh.pr_calls == [] and gh.create_pr_calls == []


def test_recovered_built_row_with_open_pr_refused_when_repo_not_allowed(tmp_path, monkeypatch):
    # review round 2, finding 2: recovering a built row that already has an
    # open PR must not bypass `[work] repos` — the allowlist gate is FIRST,
    # before the adopt lookup, so an excluded repo is refused with no
    # GitHub call and no post (was: proposed + a staff message).
    fake_worker_user(monkeypatch)
    st = admitted_built_row(tmp_path)
    routes = {**WORK_ROUTES, "work": {**WORK_ROUTES["work"], "repos": []}}
    gh = FakeWorkGh(prs=[{"number": 7, "headRefOid": SHA, "state": "OPEN"}])
    poster = FakePoster()
    dispatcher, st, _ = make_dispatcher(tmp_path, st=st, routes=routes, gh=gh, poster=poster)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["reason"]) == ("refused", "repo-not-allowed")
    assert gh.pr_calls == [] and gh.create_pr_calls == []
    assert poster.posts == [] and poster.private == []
    assert st.watch_queue_items() == []


def test_expired_built_row_refused_not_failed_when_repo_not_allowed(tmp_path, monkeypatch):
    # review round 3, finding 1: the allowlist gate precedes the deadline
    # settle — an expired row of an excluded repo is refused with no
    # GitHub call, no staff post and no digest line (was: failed deadline
    # + a staff message).
    fake_worker_user(monkeypatch)
    st = admitted_built_row(tmp_path)
    routes = {**WORK_ROUTES, "work": {**WORK_ROUTES["work"], "repos": []}}
    gh = FakeWorkGh(prs=[{"number": 7, "headRefOid": SHA, "state": "OPEN"}])
    poster = FakePoster()
    dispatcher, st, _ = make_dispatcher(tmp_path, st=st, routes=routes, gh=gh, poster=poster,
                                        now=lambda: 2001.0)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["reason"]) == ("refused", "repo-not-allowed")
    assert gh.pr_calls == [] and gh.create_pr_calls == []
    assert poster.posts == [] and poster.private == []
    assert st.watch_queue_items() == []


def test_closed_pr_fails_without_staff_waiting_message(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    branch = f"hh/work-{row['id']}"
    assert st.claim_work_run(row["id"], branch, now=10.0, turn_deadline=2000.0)
    assert st.mark_work_built(row["id"], sha=SHA, now=11.0)
    gh = FakeWorkGh(prs=[{"number": 3, "headRefOid": SHA, "state": "CLOSED"}])
    poster = FakePoster()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, poster=poster)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["reason"]) == ("failed", "pr-closed")
    assert poster.posts == []
    assert workrun.STAFF_PROPOSED_TEXT not in str(poster.posts)
    # the closed fact rides the owner digest, never a direct DM
    assert poster.private == []
    (digest,) = st.watch_queue_items()
    assert (digest["channel"], digest["ts"]) == (INTAKE, "10.0-pr-closed")
    assert (digest["route"], digest["urgency"]) == ("owner", "today")
    assert "закрыт" in digest["summary"]


def test_merged_pr_proposed_without_thread_message(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    branch = f"hh/work-{row['id']}"
    assert st.claim_work_run(row["id"], branch, now=10.0, turn_deadline=2000.0)
    assert st.mark_work_built(row["id"], sha=SHA, now=11.0)
    gh = FakeWorkGh(prs=[{"number": 8, "headRefOid": SHA, "state": "MERGED"}])
    poster = FakePoster()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, gh=gh, poster=poster)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "proposed" and fresh["pr"] == 8
    assert poster.posts == []
    # the merged fact rides the owner digest, never a direct DM
    assert poster.private == []
    (digest,) = st.watch_queue_items()
    assert (digest["channel"], digest["ts"]) == (INTAKE, "10.0-merged")
    assert (digest["route"], digest["urgency"]) == ("owner", "today")
    assert "слит" in digest["summary"] and "PR #8" in digest["summary"]


def test_repeated_work_result_event_makes_one_digest_row(tmp_path, monkeypatch):
    # the digest key (channel + thread ts + event) is stable per item event:
    # a repeat of the same event never duplicates the owner's digest line
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st)
    for _ in range(2):
        dispatcher._owner_digest(row, "proposed", "Рабочий ход готов: PR #7.")
    (digest,) = st.watch_queue_items()
    assert (digest["channel"], digest["ts"]) == (INTAKE, "10.0-proposed")
    assert (digest["route"], digest["urgency"]) == ("owner", "today")
    assert digest["summary"] == "Рабочий ход готов: PR #7."
    assert digest["permalink"] == f"https://slack.com/archives/{INTAKE}/p100"


def admitted_built_row(tmp_path):
    """Admit one work item, claim it and mark it built: publish pending."""
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"] is True
    row = st.work_item(INTAKE, "10.0")
    branch = f"hh/work-{row['id']}"
    assert st.claim_work_run(row["id"], branch, now=10.0, turn_deadline=2000.0)
    assert st.mark_work_built(row["id"], sha=SHA, now=11.0)
    return st


def test_stop_landing_mid_push_blocks_pr_and_posts(tmp_path, monkeypatch):
    # review 1: «ходы стоп» lands DURING the push — the branch is already
    # out, but no PR is created, nothing is posted and the row is not
    # proposed; after «ходы пуск» the idempotent publish resumes.
    fake_worker_user(monkeypatch)
    st = admitted_built_row(tmp_path)
    gh = FakeWorkGh(prs=[])
    git = FakeBundleGit(tip=SHA)
    poster = FakePoster()
    dispatcher, st, _ = make_dispatcher(tmp_path, st=st, gh=gh, git=git, poster=poster)
    real_push = git.push
    state = {"armed": True}

    def push_closes_valve(repo, item_id, sha, branch):
        if state["armed"]:  # the stop lands DURING this one push, then never again
            state["armed"] = False
            st.set_work_runs_stopped(True, user_id=OWNER, now=1000.0)
        return real_push(repo, item_id, sha, branch)

    git.push = push_closes_valve
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["built_at"] is not None
    assert gh.create_pr_calls == []
    assert poster.posts == [] and poster.private == []
    assert st.watch_queue_items() == []
    # after «ходы пуск» the already-pushed branch does not break the retry
    st.set_work_runs_stopped(False, user_id=OWNER, now=1001.0)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "proposed" and fresh["pr"] == 7
    assert len(gh.create_pr_calls) == 1
    assert len([c for c in git.calls if c[0] == "push"]) == 2


def test_stop_spends_no_publish_attempts_on_github_outage(tmp_path, monkeypatch):
    # review 2: restart with the stop on and a built row — GitHub failing
    # three reconciles in a row neither fails the row, nor notifies anyone,
    # nor spends a publish attempt: no external call is made at all.
    fake_worker_user(monkeypatch)
    st = admitted_built_row(tmp_path)
    gh = FakeWorkGh(prs=[], fail_pr=True)
    poster = FakePoster()
    dispatcher, st, _ = make_dispatcher(tmp_path, st=st, gh=gh, poster=poster)
    st.set_work_runs_stopped(True, user_id=OWNER, now=12.0)
    for _ in range(3):
        dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["push_attempts"]) == ("working", 0)
    assert fresh["built_at"] is not None
    assert gh.pr_calls == [] and gh.create_pr_calls == []
    assert poster.posts == [] and poster.private == []
    assert st.watch_queue_items() == []
    # the outage window over, «ходы пуск» publishes normally
    gh.fail_pr = False
    st.set_work_runs_stopped(False, user_id=OWNER, now=13.0)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "proposed" and fresh["pr"] == 7


def test_stop_landing_mid_pr_lookup_spends_no_last_attempt(tmp_path, monkeypatch):
    # review round 2, finding 1: «ходы стоп» lands DURING the third failed
    # pr lookup — the last publish attempt is NOT spent, the row is not
    # failed and nobody is notified; it stays `working`+built and the
    # idempotent publish resumes after «ходы пуск».
    fake_worker_user(monkeypatch)
    st = admitted_built_row(tmp_path)
    gh = FakeWorkGh(prs=[], fail_pr=True)
    poster = FakePoster()
    dispatcher, st, _ = make_dispatcher(tmp_path, st=st, gh=gh, poster=poster)
    dispatcher.reconcile()
    dispatcher.reconcile()
    assert st.work_item(INTAKE, "10.0")["push_attempts"] == 2
    real_run = gh.run
    state = {"armed": True}

    def run_closes_valve(argv):
        if state["armed"]:  # the stop lands DURING this one lookup, then never again
            state["armed"] = False
            st.set_work_runs_stopped(True, user_id=OWNER, now=1000.0)
        return real_run(argv)

    gh.run = run_closes_valve
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["built_at"] is not None
    assert fresh["reason"] != "pr-lookup"
    assert fresh["push_attempts"] == 2
    assert len(gh.pr_calls) == 3  # the third lookup ran; it spent nothing
    assert poster.posts == [] and poster.private == []
    assert st.watch_queue_items() == []
    # «ходы пуск»: the outage over, the publish resumes and proposes
    gh.fail_pr = False
    st.set_work_runs_stopped(False, user_id=OWNER, now=1001.0)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "proposed" and fresh["pr"] == 7
    assert fresh["push_attempts"] == 2  # the resumed pass spent no attempt either


def test_stop_landing_mid_pr_lookup_holds_the_closed_pr_failure(tmp_path, monkeypatch):
    # review round 2, audit: the same mid-lookup stop holds the pr-closed
    # failure decision too — nothing is failed and no digest row is written
    # while stopped; after «ходы пуск» the decision is taken with the valve
    # open.
    fake_worker_user(monkeypatch)
    st = admitted_built_row(tmp_path)
    gh = FakeWorkGh(prs=[{"number": 3, "headRefOid": SHA, "state": "CLOSED"}])
    poster = FakePoster()
    dispatcher, st, _ = make_dispatcher(tmp_path, st=st, gh=gh, poster=poster)
    real_run = gh.run
    state = {"armed": True}

    def run_closes_valve(argv):
        if state["armed"]:
            state["armed"] = False
            st.set_work_runs_stopped(True, user_id=OWNER, now=1000.0)
        return real_run(argv)

    gh.run = run_closes_valve
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert fresh["state"] == "working" and fresh["built_at"] is not None
    assert fresh["reason"] != "pr-closed"
    assert poster.posts == [] and poster.private == []
    assert st.watch_queue_items() == []
    st.set_work_runs_stopped(False, user_id=OWNER, now=1001.0)
    dispatcher.reconcile()
    fresh = st.work_item(INTAKE, "10.0")
    assert (fresh["state"], fresh["reason"]) == ("failed", "pr-closed")


def test_work_control_command_survives_db_lock(tmp_path, monkeypatch):
    # review 3: the flag write, its control log row, the dedup claims and
    # the inbox delete are ONE transaction — a locked db loses no command.
    eng, st, poster, runner, _ = make_listener(tmp_path)
    real = st.apply_work_runs_control
    state = {"locked": True}

    def locked_once(*args, **kwargs):
        if state["locked"]:
            state["locked"] = False
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(st, "apply_work_runs_control", locked_once)
    assert eng.handle_envelope("E1", dm_event(text="ходы стоп")) == "retrying"
    assert st.work_runs_stopped() is False
    # recovery: the still-pending inbox row applies the command exactly once
    assert eng.process_one() == ("E1", "work-runs-control")
    assert st.work_runs_stopped() is True
    assert st.work_runs_control_log_len() == 1
    assert poster.posts[-1][2] == commands.WORK_RUNS_STOP_REPLY
    # a redelivery of the same envelope is a duplicate, never a second toggle
    assert eng.handle_envelope("E1", dm_event(text="ходы стоп")) == "duplicate"
    assert st.work_runs_control_log_len() == 1

def test_work_control_from_app_or_bot_post_with_owner_id_is_ignored(tmp_path):
    # review round 4: an app/bot post (app_id / bot_id / bot_profile) or a
    # non-human subtype carrying the owner's user id must not toggle the
    # valve — the same provenance gate as roles.role_of.
    eng, st, *_ = make_listener(tmp_path)
    eng.handle_envelope("E1", dm_event())
    assert st.work_runs_stopped() is True
    for n, extra in enumerate(({"app_id": "A12345678"}, {"bot_id": "B12345678"},
                               {"bot_profile": {"id": "B1"}}, {"subtype": "bot_message"}), start=2):
        event = dict(dm_event(text="ходы пуск", ts=f"{n}.0"), **extra)
        assert eng.handle_envelope(f"E{n}", event) != "work-runs-control"
        assert st.work_runs_stopped() is True, extra
