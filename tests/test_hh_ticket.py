"""hh-ticket: code-built GitHub issues from complaint threads (PR-1a, plan
Part 1 step 1 + R4-1, S12).

Everything here pins the trust boundary of the ticket path:
- the issue is built by CODE from the trusted trigger record only: fixed
  title pattern, repository, class, permalink and the marker line — no
  message text, no author, no names/phones/emails (S12);
- one ticket per (channel, thread_ts): the durable claim precedes the gh
  call, a second identical request refuses without touching gh;
- a repo outside [work] repos is refused before any gh call (fail closed);
- only an attempted create triggers a marker lookup: an issue GitHub
  created before a crash is adopted, and gh create runs again only after
  several clean reads proved the issue absent; 2+ marker matches fail the ticket with no create (R4-1);
- a missing (or malformed) provenance record of the trigger refuses;
- the deny hook and the orchestrator allowlist agree on hh-ticket per turn
  kind (the test_hh_prompt_say_contract.py pattern).

Only the gh boundary is faked: no network, no Slack (the store and the
listener decisions are real).
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import time
import dataclasses
import json
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_hh_listener import ROUTES, AuditSpy, FakePoster, make_listener
from tools.hh import deny_hook, hh_ticket, listener, orchestrator, sayd, ticket_registry
from tools.hh import store as store_mod
from tools.hh.routing import work_repos
from tools.hh.slack_ops import Slack

INTAKE = _HH_INTAKE
REPO = "Vostos007/hollywool-agents"
OUTSIDE_REPO = "Vostos007/outside-repo"
CHANNEL_TARGET = [INTAKE, "10.0", "USTAFF1"]
MARKER = f"hh-ticket-key: {_HH_INTAKE}/10.0"


@dataclasses.dataclass
class FakeGh:
    """The listener-side gh boundary with the GhRunner surface."""

    issues: list = dataclasses.field(default_factory=list)  # [{"number": n, "body": str}]
    create_calls: list = dataclasses.field(default_factory=list)  # argvs of issue create
    search_calls: list = dataclasses.field(default_factory=list)  # argvs of issue lookups
    label_calls: list = dataclasses.field(default_factory=list)  # argvs of label create
    next_number: int = 101
    fail_create: bool = False
    fail_search: bool = False
    fail_page: int | None = None

    def run(self, argv: list) -> dict:
        if argv[0] == "api":
            self.search_calls.append(list(argv))
            endpoint = urlsplit(argv[1])
            assert endpoint.path.startswith("repos/") and endpoint.path.endswith("/issues")
            params = parse_qs(endpoint.query)
            assert "labels" not in params and params["since"] and params["state"] == ["all"]
            size, page = int(params["per_page"][0]), int(params["page"][0])
            if self.fail_search or page == self.fail_page:
                return {"exit": 1, "stdout": b"", "stderr": b"gh: auth", "timeout": False}
            return {"exit": 0, "stdout": json.dumps(self.issues[(page - 1) * size:page * size]).encode(),
                    "stderr": b"", "timeout": False}
        if argv[:2] == ["label", "create"]:
            self.label_calls.append(list(argv))
            return {"exit": 0, "stdout": b"", "stderr": b"", "timeout": False}
        if argv[:2] == ["issue", "create"]:
            self.create_calls.append(list(argv))
            if self.fail_create:
                return {"exit": 1, "stdout": b"", "stderr": b"gh: label", "timeout": False}
            number = self.next_number
            self.next_number += 1
            title = argv[argv.index("--title") + 1]
            body = argv[argv.index("--body") + 1]
            self.issues.append({"number": number, "title": title, "body": body})
            return {"exit": 0,
                    "stdout": f"https://github.com/{REPO}/issues/{number}".encode(),
                    "stderr": b"", "timeout": False}
        return {"exit": 2, "stdout": b"", "stderr": b"unexpected", "timeout": False}


def own_issue(number, repo=None, extra=""):
    """An issue as the code writes it for this thread."""
    row = {"channel": INTAKE, "thread_ts": "10.0", "repo": repo or DEMO_REPO, "cls": "money"}
    return {"number": number, "title": sayd._ticket_title(row), "body": sayd._ticket_body(row, cases=False) + extra}


def admitted_store(tmp_path, *, text="Начислите баллы покупателю, "
                                      "телефон +7 999 123-45-67, почта alice@example.invalid"):
    """A real admission + an open report turn on that thread (slot 1 target)."""
    eng, st, *_ = make_listener(tmp_path)
    event = {"type": "message", "channel": INTAKE, "channel_type": "channel",
             "ts": "10.0", "user": "USTAFF1", "text": text}
    assert eng.handle_envelope("E1", event) == "queued"
    st.pop_batch("loyalty-intake")
    st.open_turn("T1", "loyalty-intake", [list(CHANNEL_TARGET)], now="2026-11-22", authority="report")
    return st


def request(slot="1", repo=REPO):
    argv = ["create"] + ([] if slot is None else ["--slot", slot]) + ["--repo", repo]
    return {"turn_id": "T1", "ticket_argv": argv}


def create(st, gh, req=None, routes=None, audit=None):
    return sayd.handle_ticket(st, gh, routes if routes is not None else ROUTES, "T1",
                              req or request(), audit)


# --- first create: one issue, structured fields only, no PII (S12) -----------

def test_given_first_create_when_gh_runs_then_one_issue_with_marker_and_no_pii(tmp_path):
    st = admitted_store(tmp_path)
    gh = FakeGh()
    spy = AuditSpy()
    outcome = create(st, gh, audit=spy)
    assert outcome["ok"] is True, outcome
    assert len(gh.create_calls) == 1 and gh.search_calls == []
    argv = gh.create_calls[0]
    assert argv[0] == "issue" and argv[1] == "create"
    assert argv[argv.index("--repo") + 1] == REPO
    assert argv[argv.index("--label") + 1] == "staff-feedback"
    title = argv[argv.index("--title") + 1]
    body = argv[argv.index("--body") + 1]
    # the fixed title pattern and the four structured body fields
    assert title == f"staff-feedback: money {_HH_INTAKE}/10.0"
    assert "Репозиторий: " + REPO in body
    assert "Класс: money" in body
    assert f"https://slack.com/archives/{_HH_INTAKE}/p100" in body  # ts 10.0 → p100
    assert MARKER in body.splitlines()
    # S12: the trigger text carried a phone and an email — neither survives
    for leaked in ("999", "123-45", "45-67", "alice", "example.invalid", "+7", "USTAFF1"):
        assert leaked not in title, leaked
        assert leaked not in body, leaked
    # the durable row: created with the issue number
    row = st.ticket_row(INTAKE, "10.0")
    assert (row["state"], row["issue"]) == ("created", 101)
    assert any(kind == "ticket-created" for kind, _ in spy.records)


def test_given_second_identical_call_when_made_then_no_new_issue(tmp_path):
    st = admitted_store(tmp_path)
    gh = FakeGh()
    assert create(st, gh)["ok"] is True
    outcome = create(st, gh)
    assert outcome == {"ok": False, "error": "exists"}
    assert len(gh.create_calls) == 1  # nothing new hit gh create
    assert st.ticket_row(INTAKE, "10.0")["issue"] == 101


# --- refusals before gh ------------------------------------------------------

def test_given_repo_outside_work_list_when_requested_then_refused_before_gh(tmp_path):
    st = admitted_store(tmp_path)
    gh = FakeGh()
    outcome = create(st, gh, request(repo=OUTSIDE_REPO))
    assert outcome == {"ok": False, "error": "repo"}
    assert gh.create_calls == [] and gh.search_calls == []
    assert st.ticket_row(INTAKE, "10.0") is None
    # outside-repo is not in [work] repos
    assert OUTSIDE_REPO not in work_repos(ROUTES)
    assert work_repos(ROUTES) == (
        "Vostos007/hollywool-agents", "Vostos007/Hollywool-Loyalty",
        "Vostos007/hollywool-ru", "Vostos007/hollywool-infra")


def test_given_missing_provenance_when_ticket_requested_then_refused(tmp_path):
    # A3: no trusted admission record for the trigger → no issue, no gh call.
    st = store_mod.Store(tmp_path / "state.db")
    st.open_turn("T1", "loyalty-intake", [list(CHANNEL_TARGET)], now="2026-11-22", authority="report")
    gh = FakeGh()
    assert create(st, gh) == {"ok": False, "error": "provenance"}
    assert gh.create_calls == [] and gh.search_calls == []
    assert st.ticket_row(INTAKE, "10.0") is None


def test_given_wrapup_turn_when_ticket_requested_then_no_turn_refusal(tmp_path):
    st = admitted_store(tmp_path)
    st.close_all_open_turns(now="2026-11-22")
    st.open_turn("T1", "loyalty-intake", [list(CHANNEL_TARGET)], now="2026-11-22", authority="wrapup")
    gh = FakeGh()
    assert create(st, gh) == {"ok": False, "error": "no-turn"}
    assert gh.create_calls == []


def test_given_bad_argv_shapes_when_validated_then_none(tmp_path):
    st = admitted_store(tmp_path)
    gh = FakeGh()
    for bad in (["create", "--title", "free text", "--repo", REPO],
                ["create", "--repo", "../etc/passwd"],
                ["create", "--slot", "0", "--repo", REPO],
                ["create", "--repo"],
                ["list", "--repo", REPO],
                ["create", "--slot", "1", "--slot", "2", "--repo", REPO],
                ["create", "--repo", REPO, "extra"],
                []):
        outcome = sayd.handle_ticket(st, gh, ROUTES, "T1", {"turn_id": "T1", "ticket_argv": bad})
        assert outcome == {"ok": False, "error": "bad-op"}, bad
    assert gh.create_calls == [] and gh.search_calls == []


# --- R4-1: idempotency across a crash after GitHub created the issue ---------

class CrashAfterCreateStore(store_mod.Store):
    """Simulates the process dying right after gh created the issue but
    before the number became durable (R4-1's exact scenario)."""

    def __init__(self, path):
        super().__init__(path)
        self.crash_next = True

    def ticket_created(self, channel, thread_ts, issue, *, now, work=None):
        if self.crash_next:
            self.crash_next = False
            raise SystemExit("listener died right after gh issue create")
        return super().ticket_created(channel, thread_ts, issue, now=now)


def test_given_crash_after_create_when_restarted_then_issue_adopted_created_once(tmp_path):
    st = CrashAfterCreateStore(tmp_path / "state.db")
    # a real admission through the listener on the crashing store
    eng, _st, *_ = make_listener(tmp_path)
    event = {"type": "message", "channel": INTAKE, "channel_type": "channel",
             "ts": "10.0", "user": "USTAFF1", "text": "баллы не начисли"}
    assert eng.handle_envelope("E1", event) == "queued"
    st.pop_batch("loyalty-intake")
    st.open_turn("T1", "loyalty-intake", [list(CHANNEL_TARGET)], now="2026-11-22", authority="report")
    gh = FakeGh()
    with pytest.raises(SystemExit):
        create(st, gh)
    # the crash left the row mid-flight, the issue exists only on GitHub
    assert st.ticket_row(INTAKE, "10.0")["state"] == "creating"
    assert len(gh.create_calls) == 1
    # restart: a NEW store on the same state.db, the same fake GitHub
    restarted = store_mod.Store(tmp_path / "state.db")
    sayd.reconcile_tickets(restarted, gh, ROUTES)
    row = restarted.ticket_row(INTAKE, "10.0")
    assert (row["state"], row["issue"]) == ("created", 101)
    assert len(gh.create_calls) == 1  # gh create ran exactly once
    assert len(gh.search_calls) == 1  # adoption only


DEMO_REPO = "alice/demo"
DEMO_OWNER = "UDEMOOWN1"
DEMO_ROUTES = {**ROUTES, "work": {"repos": [DEMO_REPO]}, "roles": {"owner": DEMO_OWNER}}


@pytest.fixture
def cases_off(monkeypatch):
    """Without `[cases]` a lost ticket is given up, as before. Set here: the routes file differs by install."""
    for routes in (ROUTES, DEMO_ROUTES):
        monkeypatch.setitem(routes, "cases", {"enabled": False})


@pytest.fixture
def cases_on(monkeypatch):
    for routes in (ROUTES, DEMO_ROUTES):
        monkeypatch.setitem(routes, "cases", {"enabled": True})
    monkeypatch.setattr(sayd, "TICKET_SEARCH_SPACING_S", 0.0)  # passes here take no real time


def demo_ticket(st, gh, poster=None, audit=None):
    return sayd.handle_request(st, poster, "UOTHER01", lambda _p: {}, request(repo=DEMO_REPO),
                               gh=gh, routes=DEMO_ROUTES, audit=audit)


class UnindexedCreateGh(FakeGh):
    def run(self, argv):
        if "--search" in argv:
            self.search_calls.append(list(argv))
            return {"exit": 0, "stdout": b"[]", "timeout": False}
        result = super().run(argv)
        if argv[:2] == ["issue", "create"]:
            return {"exit": 124, "stdout": b"", "timeout": True}
        return result


def test_timeout_with_unindexed_issue_adopts_without_second_create(tmp_path):
    st = admitted_store(tmp_path)
    gh = UnindexedCreateGh()
    assert demo_ticket(st, gh) == {"ok": False, "error": "gh"}
    before_restart = st.ticket_row(INTAKE, "10.0")
    restarted = store_mod.Store(tmp_path / "state.db", now=1)
    sayd.reconcile_tickets(restarted, gh, DEMO_ROUTES)

    assert len(gh.create_calls) == len(gh.issues) == 1
    row = restarted.ticket_row(INTAKE, "10.0")
    assert (row["state"], row["issue"]) == ("created", 101)
    assert before_restart["state"] == "uncertain"
    # Everything updated since an hour before the claim, whatever its labels are now.
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(row["claimed_at"] - 3600))
    assert gh.search_calls == [
        ["api", f"repos/{DEMO_REPO}/issues?since={since}"
                "&state=all&sort=created&direction=asc&per_page=100&page=1"],
    ]


def attempted_ticket(st, state="uncertain", repo=DEMO_REPO):
    st.claim_ticket(INTAKE, "10.0", repo, "money", now=1)
    assert st.ticket_creating(INTAKE, "10.0", now=2)
    if state == "uncertain":
        st.ticket_uncertain(INTAKE, "10.0", now=3)


@pytest.mark.parametrize("number", [101, 201, 300])
def test_adopts_marker_on_later_page(tmp_path, number):
    st = admitted_store(tmp_path)
    attempted_ticket(st)
    gh = FakeGh(issues=[own_issue(n) if n == number else {"number": n, "body": ""}
                        for n in range(1, 301)], next_number=301)
    assert demo_ticket(st, gh)["ok"]
    assert (st.ticket_row(INTAKE, "10.0")["issue"], gh.create_calls) == (number, [])


@pytest.mark.parametrize("state", ["creating", "uncertain"])
@pytest.mark.parametrize("listing", ["empty", "short", "shifted", "error"])
def test_attempted_ticket_only_adopts(tmp_path, state, listing):
    st = admitted_store(tmp_path)
    attempted_ticket(st, state)
    hidden = own_issue(101)
    fillers = [{"number": n, "body": ""} for n in range(1, 101)]

    class ChangingGh(FakeGh):
        def run(self, argv):
            result = super().run(argv)
            if argv[0] == "api" and argv[1].endswith("&page=1"):
                if listing == "shifted":
                    self.issues.pop(0)  # #101 shifted onto the page we just read.
                if listing == "short":
                    result["stdout"] = json.dumps(fillers[:-1]).encode()
            return result

    gh = ChangingGh(issues=[] if listing == "empty" else fillers + [hidden],
                    fail_page=2 if listing == "error" else None)
    assert not demo_ticket(st, gh)["ok"]
    assert st.ticket_row(INTAKE, "10.0")["state"] == "uncertain"
    assert gh.create_calls == []
    assert gh.search_calls

    visible = FakeGh(issues=[hidden])
    sayd.reconcile_tickets(st, visible, DEMO_ROUTES)
    assert (st.ticket_row(INTAKE, "10.0")["issue"], visible.create_calls) == (101, [])


@pytest.mark.usefixtures("cases_off")
def test_adoption_read_errors_exhaust_and_notify(tmp_path):
    st = admitted_store(tmp_path)
    attempted_ticket(st, "creating")
    gh, poster = FakeGh(fail_search=True), FakePoster()
    for _ in range(4):
        sayd.reconcile_tickets(st, gh, DEMO_ROUTES, poster=poster)
    assert st.ticket_row(INTAKE, "10.0")["state"] == "failed"
    assert len(gh.search_calls) == 3 and not gh.create_calls
    assert len(poster.posts) == 1


@pytest.mark.usefixtures("cases_on")
def test_adoption_read_errors_never_count_as_absence(tmp_path):
    st = admitted_store(tmp_path)
    attempted_ticket(st, "creating")
    gh, poster = FakeGh(fail_search=True), FakePoster()
    for _ in range(4):
        sayd.reconcile_tickets(st, gh, DEMO_ROUTES, poster=poster)
    row = st.ticket_row(INTAKE, "10.0")
    assert (row["state"], row["adoption_misses"]) == ("uncertain", 0)
    assert len(gh.search_calls) == 4 and not gh.create_calls
    assert poster.posts == []


def test_ambiguous_ticket_notifies_staff_without_owner_mention(tmp_path):
    st = admitted_store(tmp_path)
    attempted_ticket(st)
    gh = FakeGh(issues=[own_issue(n) for n in (7, 8)])
    poster, audit = FakePoster(), AuditSpy()
    assert demo_ticket(st, gh, poster, audit) == {"ok": False, "error": "ambiguous"}
    assert st.ticket_row(INTAKE, "10.0")["state"] == "failed"
    assert ("ticket-failed", {"reason": "ambiguous-marker", "repo": DEMO_REPO,
                              "channel": INTAKE, "thread_ts": "10.0"}) in audit.records
    assert len(poster.posts) == 1
    channel, thread_ts, text = poster.posts[0][:3]
    assert (channel, thread_ts) == (INTAKE, "10.0")
    line, marker = text.splitlines()
    assert "<@" not in line
    assert "Найдено несколько задач" in line
    assert marker.startswith("hh-notice: ticket ")
    assert demo_ticket(st, gh, poster, audit) == {"ok": False, "error": "failed"}
    assert len(poster.posts) == 1
    assert not gh.create_calls


DEMO_BOT = "UDEMOBOT1"


class NoticeWeb:
    def __init__(self, failures=0, *, lose_ack=False, read_error=None):
        self.failures = failures
        self.lose_ack = lose_ack
        self.read_error = read_error
        self.attempts = []
        self.delivered = []
        self.reads = []
        self.old_replies = []

    def chat_postMessage(self, **kwargs):
        self.attempts.append(kwargs)
        if len(self.attempts) <= self.failures:
            raise OSError("example.invalid")
        self.delivered.append(kwargs)
        if self.lose_ack and len(self.attempts) == 1:
            raise OSError("example.invalid")
        return {"ok": True, "ts": "20.0"}

    def conversations_replies(self, *, channel, ts, limit, cursor=None):
        assert (channel, ts) == (INTAKE, "10.0")
        self.reads.append(cursor)
        if self.read_error == "exception":
            raise OSError("example.invalid")
        if self.read_error == "not-ok":
            return {"ok": False}
        if cursor is None:
            notice = self.attempts[0]
            copy = {"user": "UDEMOHUMAN1", "text": notice["text"],
                    "blocks": notice.get("blocks")}
            return {"messages": [copy], "response_metadata": {"next_cursor": "next"}}
        return {"messages": self.old_replies + [
            {"user": DEMO_BOT, "text": post["text"], "blocks": post.get("blocks")}
            for post in self.delivered
        ]}


def notice_poster(web):
    return Slack(web, bot_user=DEMO_BOT)


@pytest.mark.parametrize("line", ["hh-notice: ticket demo", "\tＨＨ－ＮＯＴＩＣＥ： ticket demo",
                                  "  Hh-Ticket-Key: demo", "ＨＨ－ＴＩＣＫＥＴ－ＫＥＹ： demo"])
def test_hh_say_neutralizes_reserved_lines(tmp_path, line):
    st = admitted_store(tmp_path)
    web = NoticeWeb()
    request = {"turn_id": "T1", "slot": 1, "text": f"Demo reply\n{line}\nRegular text"}
    assert sayd.handle_request(st, notice_poster(web), DEMO_OWNER, lambda _: {}, request)["ok"]
    assert [post["text"] for post in web.delivered] == [f"Demo reply\nцитата: {line}\nRegular text"]


@pytest.mark.parametrize("lose_ack", [True, False], ids=["lost-ack", "normal-success"])
def test_notice_delivered_once(tmp_path, lose_ack):
    st = admitted_store(tmp_path)
    attempted_ticket(st)
    gh = FakeGh(issues=[own_issue(n) for n in (7, 8)])
    web = NoticeWeb(lose_ack=lose_ack)
    assert demo_ticket(st, gh, notice_poster(web)) == {"ok": False, "error": "ambiguous"}

    restarted = store_mod.Store(tmp_path / "state.db", now=1)
    for _ in range(3):
        sayd.reconcile_tickets(restarted, gh, DEMO_ROUTES, poster=notice_poster(web))
    assert len(web.delivered) == len(web.attempts) == 1
    assert web.delivered[0]["text"].splitlines()[-1].startswith("hh-notice: ticket ")
    assert web.reads == ([None, "next"] if lose_ack else [])


@pytest.mark.parametrize("read_error", ["exception", "not-ok"])
def test_notice_read_error_never_resends(tmp_path, read_error):
    st = admitted_store(tmp_path)
    attempted_ticket(st)
    gh = FakeGh(issues=[own_issue(n) for n in (7, 8)])
    web = NoticeWeb(lose_ack=True, read_error=read_error)
    poster, audit = notice_poster(web), AuditSpy()
    assert demo_ticket(st, gh, poster, audit) == {"ok": False, "error": "ambiguous"}
    sayd.reconcile_tickets(st, gh, DEMO_ROUTES, audit=audit, poster=poster)
    assert len(web.delivered) == len(web.attempts) == 1
    assert web.reads == [None]

    web.read_error = None
    sayd.reconcile_tickets(st, gh, DEMO_ROUTES, audit=audit, poster=poster)
    assert len(web.delivered) == len(web.attempts) == 1
    assert web.reads == [None, None, "next"]


def test_notice_read_errors_exhaust_without_extra_posts(tmp_path):
    st = admitted_store(tmp_path)
    attempted_ticket(st)
    gh = FakeGh(issues=[own_issue(n) for n in (7, 8)])
    web = NoticeWeb(lose_ack=True, read_error="exception")
    poster, audit = notice_poster(web), AuditSpy()
    assert demo_ticket(st, gh, poster, audit) == {"ok": False, "error": "ambiguous"}
    for _ in range(4):
        sayd.reconcile_tickets(st, gh, DEMO_ROUTES, audit=audit, poster=poster)
    assert len(web.delivered) == len(web.attempts) == 1
    assert web.reads == [None, None]
    assert [fields["attempt"] for kind, fields in audit.records
            if kind == "ticket-notice-exhausted"] == [3]


@pytest.mark.parametrize("old_reply", [None, "untagged", "model", "wrong-owner", "inexact-marker"])
def test_notice_retried_once_on_reconcile(tmp_path, old_reply):
    st = admitted_store(tmp_path)
    attempted_ticket(st)
    gh = FakeGh(issues=[own_issue(n) for n in (7, 8)])
    web = NoticeWeb(failures=1)
    poster, audit = notice_poster(web), AuditSpy()

    assert demo_ticket(st, gh, poster, audit) == {"ok": False, "error": "ambiguous"}
    assert st.ticket_row(INTAKE, "10.0")["state"] == "failed"
    assert len(web.attempts) == 1 and not web.delivered
    if old_reply:
        # A reply may predate the outgoing guard. Check origin and text independently.
        notice = web.attempts[0]
        history = {"user": DEMO_BOT, "text": notice["text"], "blocks": notice.get("blocks")}
        if old_reply == "untagged":
            history.pop("blocks")
        elif old_reply == "model":
            history["blocks"] = [{"type": "rich_text", "block_id": "demo"}]
        elif old_reply == "wrong-owner":
            history["blocks"][0]["text"]["text"] = (
                f"<@UDEMOOTHER> {history['blocks'][0]['text']['text']}"
            )
        else:
            history["text"] += " quoted"
        web.old_replies.append(history)

    restarted = store_mod.Store(tmp_path / "state.db", now=1)
    for _ in range(2):
        sayd.reconcile_tickets(restarted, gh, DEMO_ROUTES, audit=audit, poster=poster)
    assert len(web.delivered) == 1 and len(web.attempts) == 2
    assert web.delivered[0]["thread_ts"] == "10.0"
    assert "<@" not in web.delivered[0]["text"]
    assert web.attempts[0]["text"] == web.delivered[0]["text"]
    assert web.reads == [None, "next"]  # The human copy does not count.
    assert len(gh.search_calls) == 1 and not gh.create_calls


def test_notice_retries_are_bounded_and_audited(tmp_path):
    st = admitted_store(tmp_path)
    attempted_ticket(st)
    gh = FakeGh(issues=[own_issue(n) for n in (7, 8)])
    web = NoticeWeb(failures=10)
    poster, audit = notice_poster(web), AuditSpy()
    assert demo_ticket(st, gh, poster, audit) == {"ok": False, "error": "ambiguous"}
    for _ in range(5):
        sayd.reconcile_tickets(st, gh, DEMO_ROUTES, audit=audit, poster=poster)
    assert len(web.attempts) == 3 and not web.delivered
    assert [fields["attempt"] for kind, fields in audit.records if kind == "ticket-notice-failed"] == [1, 2, 3]
    assert sum(kind == "ticket-notice-exhausted" for kind, _ in audit.records) == 1


@pytest.mark.usefixtures("cases_off")
def test_uncertain_ticket_missing_from_list_notifies_owner_on_restart(tmp_path):
    st = admitted_store(tmp_path)
    gh = FakeGh(fail_create=True)
    poster, audit = FakePoster(), AuditSpy()
    assert demo_ticket(st, gh, poster, audit) == {"ok": False, "error": "gh"}
    restarted = store_mod.Store(tmp_path / "state.db", now=1)
    for _ in range(2):
        sayd.reconcile_tickets(restarted, gh, DEMO_ROUTES, audit=audit, poster=poster)
        assert restarted.ticket_row(INTAKE, "10.0")["state"] == "uncertain"
        assert poster.posts == []
        restarted = store_mod.Store(tmp_path / "state.db", now=1)
    for _ in range(2):
        sayd.reconcile_tickets(restarted, gh, DEMO_ROUTES, audit=audit, poster=poster)
    assert len(gh.search_calls) == 3
    row = restarted.ticket_row(INTAKE, "10.0")
    assert (row["state"], row["reason"]) == ("failed", "uncertain-not-found")
    assert len(gh.create_calls) == 1
    (post,) = poster.posts
    channel, thread_ts, text = post[:3]
    assert (channel, thread_ts) == (INTAKE, "10.0")
    line, marker = text.splitlines()
    assert "<@" not in line
    assert "Не удалось проверить, создалась ли задача." in line
    assert marker.startswith("hh-notice: ticket ")


@pytest.mark.usefixtures("cases_on")
def test_proven_absent_ticket_is_created_again_after_restarts(tmp_path):
    st = admitted_store(tmp_path)
    gh = FakeGh(fail_create=True)
    poster, audit = FakePoster(), AuditSpy()
    assert demo_ticket(st, gh, poster, audit) == {"ok": False, "error": "gh"}
    restarted = store_mod.Store(tmp_path / "state.db", now=1)
    for _ in range(2):
        sayd.reconcile_tickets(restarted, gh, DEMO_ROUTES, audit=audit, poster=poster)
        assert restarted.ticket_row(INTAKE, "10.0")["state"] == "uncertain"
        assert poster.posts == []
        restarted = store_mod.Store(tmp_path / "state.db", now=1)
    # Three clean reads found nothing: the label is ensured and the create runs again.
    gh.fail_create = False
    for _ in range(2):
        sayd.reconcile_tickets(restarted, gh, DEMO_ROUTES, audit=audit, poster=poster)
    assert len(gh.search_calls) == 3
    row = restarted.ticket_row(INTAKE, "10.0")
    assert (row["state"], row["issue"]) == ("created", 101)
    assert len(gh.create_calls) == 2 and len(gh.issues) == 1
    assert gh.label_calls == [["label", "create", "staff-feedback", "-R", DEMO_REPO]]
    assert poster.posts == []


@pytest.mark.usefixtures("cases_on")
def test_recreate_stays_bounded_and_old_failures_come_back(tmp_path):
    st = admitted_store(tmp_path)
    gh = FakeGh(fail_create=True)
    demo_ticket(st, gh, FakePoster(), AuditSpy())
    st.ticket_failed(INTAKE, "10.0", "uncertain-not-found", now=1)  # as releases before this one left it
    for _ in range(30):
        sayd.reconcile_tickets(st, gh, DEMO_ROUTES)
    assert st.ticket_row(INTAKE, "10.0")["state"] == "uncertain"
    assert len(gh.create_calls) == 1 + 3  # misses 3, 6 and 9; then about once a day


def test_given_ambiguous_marker_matches_when_reconciled_then_failed_no_create(tmp_path):
    st = admitted_store(tmp_path)
    attempted_ticket(st, "creating", REPO)
    gh = FakeGh(issues=[
        own_issue(7, REPO),
        own_issue(8, REPO),
    ])
    outcome = create(st, gh)
    assert outcome == {"ok": False, "error": "ambiguous"}
    assert gh.create_calls == []
    row = st.ticket_row(INTAKE, "10.0")
    assert row["state"] == "failed" and row["reason"] == "ambiguous-marker"
    # a later retry of the same thread stays refused: the ambiguity is terminal
    assert create(st, gh) == {"ok": False, "error": "failed"}
    assert gh.create_calls == []


def test_given_existing_own_issue_then_adopted_without_create(tmp_path):
    st = admitted_store(tmp_path)
    attempted_ticket(st, "creating", REPO)
    gh = FakeGh(issues=[own_issue(55, REPO)])
    outcome = create(st, gh)
    assert outcome["ok"] is True and "55" in outcome["note"]
    assert gh.create_calls == []
    assert st.ticket_row(INTAKE, "10.0")["issue"] == 55


def test_given_marker_only_as_substring_when_searched_then_not_adopted(tmp_path):
    st = admitted_store(tmp_path)
    attempted_ticket(st, repo=REPO)
    gh = FakeGh(issues=[{"number": 9, "body": f"see {MARKER} attached"},
                        {"number": 10, "title": own_issue(10)["title"], "body": f"старый тикет\n{MARKER}\n"},
                        own_issue(11, REPO, extra="\nи ещё один тред"), own_issue(12, REPO, extra="\n")])
    assert not create(st, gh)["ok"]
    row = st.ticket_row(INTAKE, "10.0")
    assert (row["state"], row["issue"], gh.create_calls) == ("uncertain", None, [])


def test_claimed_creates_even_if_listing_would_fail(tmp_path):
    st = admitted_store(tmp_path)
    st.claim_ticket(INTAKE, "10.0", DEMO_REPO, "money", now=1)
    gh = FakeGh(fail_search=True)
    assert demo_ticket(st, gh)["ok"]
    assert len(gh.create_calls) == 1 and gh.search_calls == []


@pytest.mark.usefixtures("cases_off")
def test_given_gh_create_failure_when_retried_then_never_creates_again(tmp_path):
    st = admitted_store(tmp_path)
    gh = FakeGh(fail_create=True)
    assert create(st, gh) == {"ok": False, "error": "gh"}
    assert st.ticket_row(INTAKE, "10.0")["state"] == "uncertain"
    gh.fail_create = False
    for _ in range(2):
        assert not create(st, gh)["ok"]
        assert st.ticket_row(INTAKE, "10.0")["state"] == "uncertain"
    assert create(st, gh) == {"ok": False, "error": "failed"}
    assert st.ticket_row(INTAKE, "10.0")["reason"] == "uncertain-not-found"
    assert create(st, gh) == {"ok": False, "error": "failed"}
    assert len(gh.create_calls) == 1
    assert not gh.issues


@pytest.mark.usefixtures("cases_on")
def test_given_gh_create_failure_when_retried_then_creates_only_after_proven_absence(tmp_path):
    st = admitted_store(tmp_path)
    gh = FakeGh(fail_create=True)
    assert create(st, gh) == {"ok": False, "error": "gh"}
    assert st.ticket_row(INTAKE, "10.0")["state"] == "uncertain"
    gh.fail_create = False
    for _ in range(2):
        assert not create(st, gh)["ok"]
        assert st.ticket_row(INTAKE, "10.0")["state"] == "uncertain"
        assert len(gh.create_calls) == 1
    assert create(st, gh)["ok"] is True
    assert create(st, gh) == {"ok": False, "error": "exists"}
    assert len(gh.create_calls) == 2 and len(gh.issues) == 1


def test_unparseable_create_output_can_only_adopt(tmp_path):
    class UnparseableGh(FakeGh):
        def run(self, argv):
            result = super().run(argv)
            if argv[:2] == ["issue", "create"]:
                result["stdout"] = b"101"  # a number is not an issue URL
            return result

    st = admitted_store(tmp_path)
    gh = UnparseableGh()
    assert demo_ticket(st, gh) == {"ok": False, "error": "gh"}
    assert st.ticket_row(INTAKE, "10.0")["state"] == "uncertain"
    assert demo_ticket(st, gh)["ok"]
    assert st.ticket_row(INTAKE, "10.0")["issue"] == 101
    assert len(gh.create_calls) == 1


@pytest.mark.usefixtures("cases_off")
def test_legacy_creating_ticket_migrates_without_second_create(tmp_path):
    path = tmp_path / "state.db"
    with store_mod.sqlite3.connect(path) as db:
        db.execute(store_mod.TICKETS_SCHEMA.replace("'uncertain', ", ""))
        db.execute("INSERT INTO tickets VALUES (?, '10.0', ?, 'money', 'creating', NULL, NULL, 1, 2)",
                   (INTAKE, DEMO_REPO))
    gh = FakeGh()
    for state in ("uncertain", "uncertain", "failed", "failed"):
        st = store_mod.Store(path, now=1)
        sayd.reconcile_tickets(st, gh, DEMO_ROUTES)
        row = st.ticket_row(INTAKE, "10.0")
        assert (row["repo"], row["state"], row["claimed_at"]) == (DEMO_REPO, state, 1)
    assert row["reason"] == "uncertain-not-found"
    assert not gh.create_calls
    st.claim_ticket(INTAKE, "11.0", DEMO_REPO, "money", now=1)
    st.ticket_creating(INTAKE, "11.0", now=2)
    st.ticket_uncertain(INTAKE, "11.0", now=3)
    assert st.ticket_row(INTAKE, "11.0")["state"] == "uncertain"


@pytest.mark.usefixtures("cases_on")
def test_legacy_creating_ticket_migrates_and_is_created_once_when_absent(tmp_path):
    path = tmp_path / "state.db"
    with store_mod.sqlite3.connect(path) as db:
        db.execute(store_mod.TICKETS_SCHEMA.replace("'uncertain', ", ""))
        db.execute("INSERT INTO tickets VALUES (?, '10.0', ?, 'money', 'creating', NULL, NULL, 1, 2)",
                   (INTAKE, DEMO_REPO))
    gh = FakeGh()
    for state in ("uncertain", "uncertain", "created", "created"):
        st = store_mod.Store(path, now=1)
        sayd.reconcile_tickets(st, gh, DEMO_ROUTES)
        row = st.ticket_row(INTAKE, "10.0")
        assert (row["repo"], row["state"], row["claimed_at"]) == (DEMO_REPO, state, 1)
    assert len(gh.create_calls) == 1
    st.claim_ticket(INTAKE, "11.0", DEMO_REPO, "money", now=1)
    st.ticket_creating(INTAKE, "11.0", now=2)
    st.ticket_uncertain(INTAKE, "11.0", now=3)
    assert st.ticket_row(INTAKE, "11.0")["state"] == "uncertain"


# --- the request path (handle_request + per-turn serialization) ----------------

def test_given_handle_request_path_when_ticket_called_twice_then_single_issue(tmp_path):
    # The socket branch routes to handle_ticket under the turn's post lock;
    # two calls of the same turn cannot race past the claim.
    st = admitted_store(tmp_path)
    gh = FakeGh()
    first = sayd.handle_request(st, None, _HH_OWNER, lambda _p: {}, request(), gh=gh, routes=ROUTES)
    second = sayd.handle_request(st, None, _HH_OWNER, lambda _p: {}, request(), gh=gh, routes=ROUTES)
    assert first["ok"] is True, first
    assert second == {"ok": False, "error": "exists"}
    assert len(gh.create_calls) == 1


# --- R2-1: the reconcile ∥ request race (Codex round 1, finding 1) ----------

def test_given_reconcile_and_request_racing_same_thread_then_exactly_one_create(tmp_path):
    st = admitted_store(tmp_path)
    st.claim_ticket(INTAKE, "10.0", REPO, "money", now=1)
    gh = FakeGh()
    start = threading.Barrier(2)
    outcomes = {}

    def request_path():
        start.wait(timeout=5)
        outcomes["request"] = create(st, gh)

    def reconcile_path():
        start.wait(timeout=5)
        sayd.reconcile_tickets(st, gh, ROUTES)

    threads = [threading.Thread(target=request_path), threading.Thread(target=reconcile_path)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    assert outcomes["request"]["ok"] or outcomes["request"] == {"ok": False, "error": "exists"}
    assert len(gh.create_calls) == len(gh.issues) == 1
    assert gh.search_calls == []
    row = st.ticket_row(INTAKE, "10.0")
    assert (row["state"], row["issue"]) == ("created", 101)


def test_main_reconciles_tickets_before_the_socket_accepts_requests():
    # R2-1: the startup reconcile completes BEFORE sayd.start() binds and
    # serves — no ticket request can race the decision pass for a row the
    # crash left mid-flight.
    source = Path(listener.__file__).read_text(encoding="utf-8")
    assert "sayd.reconcile_tickets(" in source and "sayd.start(" in source
    assert source.index("sayd.reconcile_tickets(") < source.index("sayd.start(")


# --- R2-2: the repo is fixed at claim (Codex round 1, finding 2) -------------

def test_given_creating_ticket_when_retried_with_other_repo_then_refused_and_stored_repo_kept(tmp_path):
    # Given a create with unknown outcome, a retry for another allowed repo
    # is refused before any gh call. Only the stored repo may be listed.
    st = admitted_store(tmp_path)
    gh = UnindexedCreateGh()
    assert create(st, gh)["ok"] is False
    assert st.ticket_row(INTAKE, "10.0")["state"] == "uncertain"
    other = "Vostos007/Hollywool-Loyalty"  # inside [work] repos — must STILL be refused
    spy = AuditSpy()
    outcome = create(st, gh, request(repo=other), audit=spy)
    assert outcome == {"ok": False, "error": "repo"}
    for argv in gh.search_calls + gh.create_calls:
        assert other not in argv  # the retry never even searched the wrong repo
    row = st.ticket_row(INTAKE, "10.0")
    assert row["repo"] == REPO and row["state"] == "uncertain"
    assert any(kind == "ticket-refused" and fields.get("reason") == "repo-mismatch"
               for kind, fields in spy.records)
    # The same-repo retry adopts the already created issue.
    assert create(st, gh)["ok"] is True
    assert len(gh.create_calls) == 1
    for argv in gh.create_calls:
        assert argv[argv.index("--repo") + 1] == REPO
    for argv in gh.search_calls:
        assert urlsplit(argv[1]).path == f"repos/{REPO}/issues"
    assert st.ticket_row(INTAKE, "10.0")["issue"] == 101


# --- R2-3: `creating` durable before every create, reconcile included (f3) ---

def test_given_stop_right_after_claim_when_reconciled_then_creating_before_create(tmp_path):
    # Given a crash right after the durable claim (row still `claimed`),
    # When the restart reconcile runs, Then the row reads `creating` at the
    # moment gh issue create is called (R4-1: durable before EVERY create
    # call, the reconcile path included), and the reconcile finishes it.
    st = admitted_store(tmp_path)
    st.claim_ticket(INTAKE, "10.0", REPO, "money", now=1.0)
    assert st.ticket_row(INTAKE, "10.0")["state"] == "claimed"
    states_at_create = []

    class StateSpyGh(FakeGh):
        def run(self, argv):
            if argv[:2] == ["issue", "create"]:
                states_at_create.append(st.ticket_row(INTAKE, "10.0")["state"])
            return super().run(argv)

    gh = StateSpyGh()
    sayd.reconcile_tickets(st, gh, ROUTES)
    assert states_at_create == ["creating"]  # never `claimed` at create time
    assert gh.search_calls == []
    row = st.ticket_row(INTAKE, "10.0")
    assert (row["state"], row["issue"]) == ("created", 101)


# --- the client and the registry ---------------------------------------------

def test_ticket_registry_shapes():
    assert ticket_registry.validate(["create", "--slot", "1", "--repo", REPO]) == \
        {"op": "create", "slot": 1, "repo": REPO}
    assert ticket_registry.validate(["create", "--slot=2", "--repo", REPO]) == \
        {"op": "create", "slot": 2, "repo": REPO}
    assert ticket_registry.validate(["create", "--repo=" + REPO]) == \
        {"op": "create", "slot": None, "repo": REPO}
    assert ticket_registry.validate(["create", "--repo", REPO, "--slot", "3"]) == \
        {"op": "create", "slot": 3, "repo": REPO}
    for bad in (["create"], ["close", "--repo", REPO], ["create", "--repo", "no-slash"],
                ["create", "--slot", "100", "--repo", REPO], ["create", "--slot", "01", "--repo", REPO],
                [""], ["create", "--repo", REPO, "--extra", "x"]):
        assert ticket_registry.validate(bad) is None, bad


def test_hh_ticket_client_builds_an_id_only_request():
    env = {"HH_SAY_SOCKET": "/run/hh.sock", "HH_TURN_ID": "T1"}
    parsed = hh_ticket.build_request(["create", "--slot", "1", "--repo", REPO], env)
    assert parsed[0] == {"turn_id": "T1", "ticket_argv": ["create", "--slot", "1", "--repo", REPO]}
    assert parsed[1] == "/run/hh.sock"
    # a shape the registry refuses never reaches the socket
    assert hh_ticket.build_request(["create", "--title", "x"], env) is None
    assert hh_ticket.build_request(["create", "--repo", REPO], {}) is None


class _FakeConn:
    def __init__(self, response: bytes):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def sendall(self, data):
        return None

    def recv(self, _size):
        return self._response


def test_hh_ticket_client_prints_note_and_exits_zero(capsys):
    env = {"HH_SAY_SOCKET": "/run/hh.sock", "HH_TURN_ID": "T1"}
    ok = ("{\"ok\": true, \"note\": \"\u0441\u043e\u0437\u0434\u0430\u043d\u0430 issue #101\"}\n").encode("utf-8")
    code = hh_ticket.run(["create", "--repo", REPO], env=env,
                         connect=lambda _path: _FakeConn(ok))
    assert code == 0
    assert "issue #101" in capsys.readouterr().out
    refused = '{"ok": false, "error": "repo"}\n'.encode("utf-8")
    code = hh_ticket.run(["create", "--repo", REPO], env=env,
                         connect=lambda _path: _FakeConn(refused))
    assert code == 3
    assert "\u0440\u0435\u043f\u043e\u0437\u0438\u0442\u043e\u0440\u0438\u0439" in capsys.readouterr().err


# --- contract: the hook and the allowlist agree (prompt_say_contract pattern) --

def test_hook_and_allowlist_agree_on_hh_ticket_per_turn_kind():
    # Given hh-ticket is teachable to the model, When both borders decide
    # for each turn kind the plan allows (triage/report and task), Then the
    # allowlist carries the tool AND the hook allows exactly the registry
    # shapes — the two layers can never drift apart.
    allowed_shapes = (
        'hh-ticket create --slot 1 --repo ' + REPO,
        'hh-ticket create --slot=2 --repo ' + REPO,
        'hh-ticket create --repo ' + REPO,
    )
    for authority in ("task", "report"):
        assert "Bash(hh-ticket:*)" in orchestrator.allowed_tools(authority), authority
        assert "hh-ticket" in deny_hook.BASH_FIRST_WORD[authority], authority
        for shape in allowed_shapes:
            assert deny_hook.decide("Bash", {"command": shape}, authority) is None, (authority, shape)
    for authority in ("task", "report"):
        denied_shapes = (
            'hh-ticket create --title free --repo ' + REPO,       # free text: never a title from the model
            'hh-ticket create --repo ../etc/passwd',              # not an OWNER/NAME repo
            'hh-ticket create --slot 0 --repo ' + REPO,           # zero slot
            'hh-ticket list --repo ' + REPO,                      # unknown op
            'hh-ticket create --slot 1 --repo ' + REPO + ' extra',  # trailing junk
            'hh-ticket create --body "phone +7 999" --repo ' + REPO,  # free text body
        )
        for shape in denied_shapes:
            assert deny_hook.decide("Bash", {"command": shape}, authority) == "deny", (authority, shape)
