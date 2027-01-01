"""The way back: complaint -> issue -> answer in the same thread (tools/hh/cases.py).

GitHub and Slack are faked at their one boundary; store, sayd and the loop are real."""
import json
import os
import random
import shutil
import sqlite3
import time
import types

import pytest

from tests.test_hh_listener import AuditSpy, FakePoster
from tools.hh import cases, inbox, sayd, workrun
from tools.hh import store as store_mod
from tools.hh.slack_ops import Slack as RealSlack
from tools.hh.slack_ops import SlackError, SlackPostRejected

SITE = sayd.SITE_INTAKE_CHANNEL
REPO = "Vostos007/hollywool-ru"
ROUTES = {"work": {"repos": [REPO, inbox.DEFAULT_REPO]},
          "cases": {"enabled": True, "site_repo": REPO, "reply_authors": ["Vostos007"]}}
ROOT = "1797000100.000001"


class Gh:
    """GitHub as a dict of issues."""

    def __init__(self):
        self.issues, self.calls, self.down, self.dead_repo = {}, [], set(), None

    def run(self, argv):
        self.calls.append(list(argv))
        def done(value=b"", code=0):
            return {"exit": code, "stdout": value, "stderr": b"", "timeout": False}
        verb = argv[1] if argv[0] == "issue" else argv[0]
        if verb in self.down or (verb == "view" and self.dead_repo in argv):
            return done(code=1)
        if verb == "api" and "/events" in argv[1]:
            repo, number = argv[1][len("repos/"):].split("/issues/")
            events = self.issues[repo, int(number.split("/")[0])].get("reopened", [])
            return done("".join(f"{at}\n" for at in events).encode(), code=int("events" in self.down))
        if verb == "api":
            repo, query = argv[1][len("repos/"):].split("/issues?")
            label = query.split("labels=")[1].split("&")[0] if "labels=" in query else None
            return done(json.dumps([{"number": n, "body": i["body"], "title": i.get("title", "")} for (r, n), i in self.issues.items()
                                    if r == repo and label in (None, i["label"])]).encode())
        if verb == "create":
            repo, number = argv[argv.index("--repo") + 1], 1 + len(self.issues)
            self.issues[repo, number] = {"state": "OPEN", "assignees": [], "comments": [], "updatedAt": _iso(0),
                                         "body": argv[argv.index("--body") + 1],
                                         "title": argv[argv.index("--title") + 1],
                                         "label": argv[argv.index("--label") + 1]}
            return done(f"https://github.com/{repo}/issues/{number}".encode())
        if argv[0] == "issue":
            issue = self.issues[argv[argv.index("-R") + 1], int(argv[2])]
            if verb == "view":
                asked = argv[argv.index("--json") + 1].split(",")  # GitHub returns nothing else
                return done(json.dumps({name: issue[name] for name in asked}).encode())
            return done()
        return done()

    @staticmethod
    def reopen(issue, at=0.0):
        if issue["state"] == "CLOSED":
            issue.update(state="OPEN", updatedAt=_iso(at), reopened=[*issue.get("reopened", []), _iso(at)])

    @staticmethod
    def say(issue, body, login="Vostos007", at=0.0):
        issue["comments"].append({"id": f"IC_{len(issue['comments'])}", "author": {"login": login}, "body": body,
                                  "createdAt": _iso(at), "includesCreatedEdit": False})


def _iso(shift):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + shift))


class Slack(FakePoster):
    bot_user = "UBOT"
    lose = False    # delivered, but the client saw an unknown outcome
    lost = ""       # an answer with these words never arrives, the client saw an unknown outcome
    reject = False

    def __init__(self):
        super().__init__()

    has_block = RealSlack.has_block

    def post(self, channel, text, thread_ts=None, *, block_id=None, **style):
        return self.post_thread(channel, thread_ts, text, block_id=block_id, **style)

    def post_thread(self, channel, thread_ts, text, block_id=None, **style):
        if self.reject:
            raise SlackPostRejected()
        if self.lost and self.lost in text:
            raise SlackError()
        self.thread_messages.setdefault((channel, thread_ts), []).append(
            {"user": self.bot_user, "text": text, "blocks": [{"type": "section", "block_id": block_id}]})
        super().post_thread(channel, thread_ts, text, **style)
        if self.lose:
            raise SlackError()

    @property
    def texts(self):
        return [post[2] for post in self.posts]


class World:
    def __init__(self, tmp_path):
        self.store = store_mod.Store(tmp_path / "state.db")
        self.store._db.execute("PRAGMA synchronous = OFF")  # a stop here is an exception, not a power cut
        self.gh, self.slack, self.audit = Gh(), Slack(), AuditSpy()
        self.inbox = inbox.Inbox(state_dir=tmp_path, gh=self.gh)
        self.clock = time.time()
        sayd.reconcile_tickets(self.store, self.gh, ROUTES, self.audit, poster=self.slack)  # the listener's start
        self.loop = cases.CaseLoop(store=self.store, gh=self.gh, routes=ROUTES, poster=self.slack,
                                   audit=self.audit, inbox=self.inbox, now=lambda: self.clock)

    def admit(self, ts):
        with self.store._lock, self.store._db:
            self.store._db.execute(
                "INSERT INTO admission_provenance VALUES (?, ?, 'U1', 'extended', NULL, 'safe', 0, 0, 0, ?, 1)",
                (SITE, ts, f"E{ts}"))

    def complain(self, ts=ROOT, root=ROOT, turn="T1"):
        self.admit(ts)
        self.store.open_turn(turn, "site-intake", [[SITE, root, "U1"]], now="2026-12-23", authority="report",
                             trigger_ts=ts)
        return sayd.handle_request(self.store, self.slack, "UOWNER", lambda p: {},
                                   {"turn_id": turn, "text": "Не работает фильтр", "slot": 1, "handoff": True},
                                   self.audit, gh=self.gh, routes={**INTAKE_ROUTES, **ROUTES}, inbox=self.inbox)

    def tick(self, after=cases.POLL_S):
        self.clock += after
        sayd.reconcile_tickets(self.store, self.gh, ROUTES, self.audit, poster=self.slack)
        self.loop.tick()
        self.inbox.drain()  # the listener's idle loop does the same

    @property
    def issue(self):
        return next(i for (repo, _), i in self.gh.issues.items() if repo == REPO)

    def close(self, *comments):
        for body in comments:
            self.gh.say(self.issue, body, at=1)
        self.shut(self.issue)

    @staticmethod
    def shut(issue):
        issue["state"] = "CLOSED"

    def rows(self):
        return self.store.watch_queue_items()

    def raised(self):
        return [i for (repo, _), i in self.gh.issues.items() if repo == inbox.DEFAULT_REPO]


from tools.hh.routing import ROUTES_FILE, load_routes  # noqa: E402

INTAKE_ROUTES = load_routes(ROUTES_FILE)


@pytest.fixture(autouse=True)
def _no_spacing(monkeypatch):
    """A pass here takes no real time; test_quick_searches_are_one_search sets the real spacing."""
    monkeypatch.setattr(sayd, "TICKET_SEARCH_SPACING_S", 0.0)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_site_ack_names_only_the_confirmed_step():
    assert sayd.site_handoff_ack("created") == "Задача зарегистрирована."
    assert cases.ACK_LATE_TEXT == "Задача зарегистрирована."
    assert sayd.site_handoff_ack("pending") == "Обращение записал."
    assert sayd.site_handoff_ack("off") == "Добавил обращение в очередь."


def test_complaint_becomes_an_issue_a_worker_item_and_gets_its_answer(world):
    assert world.complain() == {"ok": True}
    assert world.slack.texts == [sayd.SITE_DIGEST_ACK]
    assert f"hh-ticket-key: {SITE}/{ROOT}" in world.issue["body"].splitlines()
    assert "фильтр" not in world.issue["body"]  # no complaint text on GitHub
    assert world.store.work_item(SITE, ROOT)["state"] == "queued"
    world.tick()
    assert len(world.slack.posts) == 1  # nothing to say yet
    world.close("заметка для себя", "hh-reply: Фильтр исправлен, <@UOWNER> проверьте.")
    world.tick()
    assert len(world.slack.posts) == 2 and world.slack.posts[1][:2] == (SITE, ROOT)
    assert "Фильтр исправлен" in world.slack.texts[1]
    assert world.rows() == [] and world.store.case(SITE, ROOT)["state"] == "closed"
    world.tick()
    assert len(world.slack.posts) == 2


def test_no_issue_means_no_promise_then_a_late_ack(world):
    world.gh.down.add("create")
    assert world.complain() == {"ok": True}
    assert world.slack.texts == [sayd.SITE_PENDING_ACK]
    world.gh.down.clear()
    for _ in range(4):
        world.tick()
    assert world.slack.texts == [sayd.SITE_PENDING_ACK, cases.ACK_LATE_TEXT]


def test_a_filed_issue_is_not_denied_when_its_row_cannot_be_marked(world, monkeypatch):
    def broken(*_, **__):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(world.store, "watch_carry", broken)
    world.complain()
    assert world.issue["state"] == "OPEN" and world.slack.texts == [sayd.SITE_DIGEST_ACK]


def test_a_handoff_cut_before_its_row_is_taken_again(world, monkeypatch):
    class Killed(BaseException):
        pass

    real = world.store._watch_queue_insert

    def killed(*_, **__):
        raise Killed

    monkeypatch.setattr(world.store, "_watch_queue_insert", killed)
    with pytest.raises(Killed):
        world.complain()
    monkeypatch.setattr(world.store, "_watch_queue_insert", real)
    monkeypatch.setattr(world, "admit", lambda _ts: None)  # admitted before the cut
    assert world.complain() == {"ok": True}
    assert world.slack.texts == [sayd.SITE_DIGEST_ACK]


def test_a_sent_ack_whose_record_failed_is_not_said_again(world, monkeypatch):
    real, broken = world.store.case_set, [True]

    def case_set(channel, thread_ts, **values):
        if broken and values.get("ack_due") == 0:
            broken.clear()
            raise sqlite3.OperationalError("disk I/O error")
        return real(channel, thread_ts, **values)

    monkeypatch.setattr(world.store, "case_set", case_set)
    world.complain()
    assert not broken and world.store.case(SITE, ROOT)["ack_due"] == 1
    for _ in range(4):
        world.tick(200)
    assert world.slack.texts == [sayd.SITE_DIGEST_ACK]
    assert world.store.case(SITE, ROOT)["ack_due"] == 0


@pytest.mark.parametrize("comments, login", [((), "Vostos007"), (("готово",), "Vostos007"),
                                             (("hh-reply: всё починено",), "stranger")])
def test_closed_without_a_trusted_answer_is_raised_not_invented(world, comments, login):
    world.complain()
    for body in comments:
        world.gh.say(world.issue, body, login=login, at=1)
    world.issue["state"] = "CLOSED"
    world.tick()
    world.tick()
    assert world.slack.texts == [sayd.SITE_DIGEST_ACK]
    (raised,) = world.raised()  # once, not on every pass
    assert f"{REPO}#1" in raised["body"] and "закрыта без" in raised["body"]
    assert world.rows()
    world.tick(cases.RAISE_EVERY_S)
    assert len(world.raised()) == 2  # still stuck: raised again


def test_dash_closes_without_a_post(world):
    world.complain()
    world.close("hh-reply: -")
    world.tick()
    assert len(world.slack.posts) == 1 and world.rows() == []


def test_unknown_send_outcome_is_read_back_not_repeated(world):
    world.complain()
    world.close("hh-reply: Исправили, сумма 1 200 ₽ & доставка.")
    world.slack.lose = True
    world.tick()
    assert world.store.case(SITE, ROOT)["state"] == "open"
    world.slack.lose = False
    world.tick()
    assert len(world.slack.posts) == 2 and world.store.case(SITE, ROOT)["state"] == "closed"


def test_rejected_send_is_retried_and_raised(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.slack.reject = True
    world.tick()
    assert "не уходит" in world.raised()[0]["body"]
    world.slack.reject = False
    world.tick()
    assert world.slack.texts[-1] == "Исправили."


def test_worker_and_assignee_keep_a_case_quiet_until_they_stall(world):
    world.complain()
    world.tick()
    assert world.raised() == []
    world.tick(cases.WORKER_GRACE_S)
    assert "автоход ждёт" in world.raised()[0]["body"]
    world.issue["assignees"] = [{"login": "someone"}]
    world.tick(cases.TAKEN_S - 2 * cases.WORKER_GRACE_S)
    assert len(world.raised()) == 1
    world.tick(cases.RAISE_EVERY_S)
    assert "молчит" in world.raised()[1]["body"]


def test_old_queue_rows_get_an_issue_without_a_worker_or_a_post(world):
    world.admit("1797000090.000001")
    world.store.claim_site_owner_handoff((SITE, "1797000080.000001", "1797000090.000001"))
    world.store.watch_enqueue_item({"channel": SITE, "ts": "1797000090.000001", "who": "U1", "summary": "s",
                                    "permalink": "p", "route": "owner", "urgency": "later"},
                                   now=time.time() - 86400)
    world.tick()
    assert f"hh-ticket-key: {SITE}/1797000080.000001" in world.issue["body"]
    item = world.store.work_item(SITE, "1797000080.000001")
    assert (item["state"], item["reason"]) == ("refused", "backlog")
    assert world.slack.posts == []
    assert "backlog" in world.raised()[0]["body"]
    world.close("hh-reply: -")
    world.tick()
    assert world.rows() == []


@pytest.mark.parametrize("known", [False, True])  # given up before the cases table existed, or with `[cases]` off
def test_revived_old_ticket_starts_without_a_worker(world, known):
    world.admit(ROOT)
    world.store.claim_ticket(SITE, ROOT, REPO, "safe", now=1)
    world.store.ticket_creating(SITE, ROOT, now=2)
    world.store.ticket_failed(SITE, ROOT, "uncertain-not-found", now=3)
    if not known:
        with world.store._lock, world.store._db:
            world.store._db.execute("DELETE FROM cases")
    for _ in range(3):
        world.tick()
    assert world.store.ticket_row(SITE, ROOT)["state"] == "created"
    assert world.store.work_item(SITE, ROOT)["reason"] == "backlog"
    assert world.slack.posts == []


OFF = {**ROUTES, "cases": {**ROUTES["cases"], "enabled": False}}


@pytest.mark.parametrize("verb", ["label", "create"])
def test_a_stopped_second_create_is_not_repeated_with_cases_off(world, verb):
    world.gh.down.add("create")
    _by_ticket(world)
    world.gh.down.clear()
    real = world.gh.run

    def run(argv):
        if verb in argv[:2]:
            raise Stop
        return real(argv)
    world.gh.run = run
    with pytest.raises(Stop):
        for _ in range(4):
            world.tick()
    world.gh.run = real
    world.gh.calls.clear()
    for _ in range(4):
        sayd.reconcile_tickets(world.store, world.gh, OFF, world.audit, poster=world.slack)
    assert world.gh.issues == {} and world.store.ticket_row(SITE, ROOT)["state"] == "failed"


def test_quick_searches_are_one_search(world, monkeypatch):
    monkeypatch.setattr(sayd, "TICKET_SEARCH_SPACING_S", 50.0)
    clock = [time.time()]
    monkeypatch.setattr(sayd.time, "time", lambda: clock[0])
    world.gh.down.add("create")
    _by_ticket(world)
    world.gh.calls.clear()
    for _ in range(12):  # GitHub is still filing the first one
        clock[0] += 1
        sayd.reconcile_tickets(world.store, world.gh, ROUTES, world.audit, poster=world.slack)
    assert not [argv for argv in world.gh.calls if argv[1] == "create"]
    for _ in range(3):
        clock[0] += 60
        sayd.reconcile_tickets(world.store, world.gh, ROUTES, world.audit, poster=world.slack)
    assert len([argv for argv in world.gh.calls if argv[:2] == ["issue", "create"]]) == 1


def test_a_slow_answer_does_not_make_a_quick_search_count(world, monkeypatch):
    monkeypatch.setattr(sayd, "TICKET_SEARCH_SPACING_S", 50.0)
    clock, real = [time.time()], world.gh.run
    monkeypatch.setattr(sayd.time, "time", lambda: clock[0])
    world.gh.down.add("create")
    _by_ticket(world)

    def slow(argv):
        result = real(argv)
        clock[0] += 40.0 if argv[0] == "api" else 0.0
        return result
    world.gh.run = slow
    for _ in range(4):  # asked 20, 80, 20 and 80 seconds after the last one that counted
        clock[0] += 20.0
        sayd.reconcile_tickets(world.store, world.gh, ROUTES, world.audit, poster=world.slack)
    assert world.store.ticket_row(SITE, ROOT)["adoption_misses"] == 2


def test_a_hidden_answer_is_not_sent(world):
    world.complain()
    world.gh.say(world.issue, "hh-reply: Устарело.", at=1)
    world.issue["comments"][-1]["isMinimized"] = True
    world.close()
    world.tick()
    assert not any("Устарело" in text for text in world.slack.texts)
    assert "скрыли" in world.raised()[0]["body"]


def test_a_second_create_with_a_lost_answer_keeps_its_three_searches_with_cases_off(world):
    world.gh.down.add("create")
    _by_ticket(world)
    world.gh.down.clear()
    real = world.gh.run

    def lost(argv):
        result = real(argv)
        return {**result, "exit": 1, "stdout": b""} if argv[:2] == ["issue", "create"] else result
    world.gh.run = lost
    while not world.gh.issues:
        world.tick()
    assert world.store.ticket_row(SITE, ROOT)["adoption_misses"] >= sayd.TICKET_ADOPTION_MAX_ATTEMPTS

    def unread(argv):
        return {"exit": 1, "stdout": b"", "timeout": False} if "/issues?" in argv[1] else real(argv)
    for run in (unread, unread, real):
        world.gh.run = run
        sayd.reconcile_tickets(world.store, world.gh, OFF, world.audit, poster=world.slack)
    assert world.store.ticket_row(SITE, ROOT)["state"] == "created" and len(world.gh.issues) == 1
    assert world.store.work_item(SITE, ROOT) is not None


def test_a_backlog_ticket_found_with_cases_off_goes_to_the_worker(world):
    world.admit(ROOT)
    world.store.claim_ticket(SITE, ROOT, REPO, "safe", now=1, worker=False)
    sayd.reconcile_tickets(world.store, world.gh, OFF, world.audit, poster=world.slack)
    assert world.store.work_item(SITE, ROOT)["state"] == "queued"


@pytest.mark.parametrize("filed", [True, False])
def test_with_cases_off_a_carried_complaint_goes_to_the_digest(world, monkeypatch, filed):
    if not filed:
        _broken(monkeypatch)
    world.complain()
    assert world.store.watch_unsent_items(max_attempts=9) == []
    sayd.reconcile_tickets(world.store, world.gh, OFF, world.audit, poster=world.slack)
    assert [r["ts"] for r in world.store.watch_unsent_items(max_attempts=9)] == [ROOT]


@pytest.mark.parametrize("change", ["withdraw", "edit", "reopen", "reopen and close", "all in one second"])
def test_an_answer_changed_while_github_is_read_is_not_sent(world, change):
    world.complain()
    world.close("hh-reply: Исправили.")
    real = world.gh.run

    def run(argv):
        result = real(argv)
        if "/events" in argv[1]:
            world.gh.run = real
            if change == "withdraw":
                world.issue["comments"].pop()
            elif change == "edit":
                world.issue["comments"][0].update(body="hh-reply: Чужой текст.", includesCreatedEdit=True)
            else:
                before = world.issue["updatedAt"]
                world.gh.reopen(world.issue, at=60)
                if change != "reopen":
                    world.shut(world.issue)
                if change == "all in one second":
                    world.issue["updatedAt"] = before
        return result
    world.gh.run = run
    world.tick()
    assert len(world.slack.texts) == 1
    world.tick()
    assert len(world.slack.texts) == 1


@pytest.mark.parametrize("flag", [True, None])  # None: GitHub did not say
@pytest.mark.parametrize("answered", [False, True])
def test_an_edited_comment_is_never_sent_and_is_raised(world, answered, flag):
    world.complain()
    world.close("hh-reply: Первый.")
    if answered:
        world.tick()
    world.gh.say(world.issue, "hh-reply: Чужой текст.", at=5)
    world.issue["comments"][-1]["includesCreatedEdit"] = flag
    world.tick(cases.AFTER_ANSWER_EVERY_S + 1)
    world.tick()
    assert world.slack.texts[1:] == (["Первый."] if answered else [])
    (raised,) = world.raised()
    assert "нужен новый" in raised["body"]
    world.gh.say(world.issue, "hh-reply: Верный.", at=9)
    world.tick()
    assert world.slack.texts[-1] == "Верный." and world.store.case(SITE, ROOT)["state"] == "closed"


def test_a_row_whose_digest_attempts_ran_out_is_shown_again(world):
    _backlog(world)
    with world.store._lock, world.store._db:
        world.store._db.execute("UPDATE watch_queue SET sent_at = NULL, sent_kind = NULL, send_attempts = 9")
    world.tick()
    sayd.reconcile_tickets(world.store, world.gh, OFF, world.audit, poster=world.slack)
    assert [r["ts"] for r in world.store.watch_unsent_items(max_attempts=5)] == [ROOT]


@pytest.mark.parametrize("answered", [False, True])
@pytest.mark.parametrize("edited, why", [(True, "нужен новый"), (False, "закрыта без")])
def test_an_empty_answer_is_raised(world, answered, edited, why):
    world.complain()
    world.close(*(["hh-reply: Первый."] if answered else []))
    if answered:
        world.tick()
    world.gh.say(world.issue, "hh-reply:", at=5)
    world.issue["comments"][-1]["includesCreatedEdit"] = edited
    world.tick(cases.AFTER_ANSWER_EVERY_S + 1)
    world.tick()
    assert why in world.raised()[0]["body"] and len(world.slack.texts) == 1 + answered


def test_an_issue_that_never_holds_still_is_raised(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    real = world.gh.run

    def run(argv):
        result = real(argv)
        if "/events" in argv[1]:
            world.gh.say(world.issue, "ещё заметка", at=1)
        return result
    world.gh.run = run
    for _ in range(30):
        world.tick()
    (raised,) = world.raised()
    assert "меняется" in raised["body"] and len(world.slack.texts) == 1


def test_a_copied_title_does_not_tie_the_issue_of_another_thread(world):
    other = "1797000200.000002"
    world.complain(other, root=other, turn="T2")
    world.gh.down.add("create")
    world.complain()
    world.issue.update(title=MINE, body=WRITTEN)
    for _ in range(2):
        world.tick()
    assert world.store.ticket_row(SITE, ROOT)["issue"] is None
    world.gh.down.clear()
    for _ in range(3):
        world.tick()
    assert world.store.ticket_row(SITE, ROOT)["issue"] != world.store.ticket_row(SITE, other)["issue"]


OURS, OTHER = f"hh-ticket-key: {SITE}/{ROOT}", f"hh-ticket-key: {SITE}/1797000200.000002"
LINK, FOREIGN = f"https://slack.com/archives/{SITE}/p{ROOT.replace('.', '')}", f"https://slack.com/archives/{SITE}/p1797000200000002"
MINE, THEIRS = f"staff-feedback: safe {SITE}/{ROOT}", f"staff-feedback: safe {SITE}/1797000200.000002"


OURS_ROW = {"channel": SITE, "thread_ts": ROOT, "repo": REPO, "cls": "safe"}
WRITTEN, WRITTEN_OFF = (sayd._ticket_body(OURS_ROW, cases=on) for on in (True, False))


@pytest.mark.parametrize("body, title, ours", [
    (WRITTEN, MINE, True), (WRITTEN_OFF, MINE, True), (WRITTEN.replace("\n", "\r\n"), MINE, False),
    (WRITTEN + "\n", MINE, False), (WRITTEN.replace("\n", "\u2028", 1), MINE, False), (WRITTEN, "Фильтр", False), (WRITTEN, THEIRS, False), ("", MINE, False),
    (None, MINE, False), (OURS, MINE, False), (f"{WRITTEN}\nещё {SITE}/1797000200\\.000002", MINE, False),
    (f"{WRITTEN}\n{OTHER}", MINE, False), (WRITTEN.replace(OURS, OTHER), MINE, False),
    (WRITTEN.replace(LINK, FOREIGN), MINE, False), (f"> {WRITTEN}", MINE, False), (WRITTEN, f"{MINE} [сайт]", False),
    (WRITTEN.replace(REPO, "Vostos007/hollywool-infra"), MINE, False), (OTHER, THEIRS, False),
])
def test_only_the_text_the_code_writes_is_ours(body, title, ours):
    assert sayd._page_matches([{"number": 7, "body": body, "title": title}], OURS_ROW) == ([7] if ours else [])


def _create_unheard(world):
    """GitHub makes the issue, its answer does not arrive."""
    real = world.gh.run

    def lost(argv):
        result = real(argv)
        return {**result, "exit": 1, "stdout": b""} if argv[:2] == ["issue", "create"] else result
    world.gh.run = lost
    world.complain()
    world.gh.run = real


@pytest.mark.parametrize("change", [{"body": OTHER}, {"title": THEIRS}, {"body": f"{WRITTEN}\nи {SITE}/1797000200\\.000002"},
                                    {"title": THEIRS, "body": f"{OTHER}\n> {OURS}\n{LINK}"}])
def test_a_mixed_up_issue_answers_nobody_and_the_thread_gets_its_own(world, change):
    _create_unheard(world)
    world.issue.update(change)
    world.close("hh-reply: Ответ неизвестно кому.")
    for _ in range(5):
        world.tick()
    assert [n for repo, n in world.gh.issues if repo == REPO] == [1, 2]
    assert world.store.ticket_row(SITE, ROOT)["issue"] == 2
    assert not any("неизвестно кому" in text for text in world.slack.texts)


def test_an_issue_that_only_mentions_the_thread_does_not_hide_the_real_one(world):
    _create_unheard(world)
    world.gh.issues[REPO, 9999] = {"body": f"Сводка:\n{WRITTEN}\n{FOREIGN}", "title": MINE, "label": ""}
    world.tick()
    assert world.store.ticket_row(SITE, ROOT)["issue"] == 1


def test_the_issue_of_another_thread_is_never_taken_over(world):
    other = "1797000200.000002"
    world.complain(other, root=other, turn="T2")
    world.gh.down.add("create")
    world.complain()
    world.issue.update(title=MINE, body=WRITTEN)
    for _ in range(2):
        world.tick()
    assert world.store.ticket_row(SITE, ROOT)["issue"] is None


def test_a_reopening_in_the_second_of_the_answer_is_not_missed(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    at = world.issue["comments"][0]["createdAt"]
    world.issue.update(updatedAt=at, reopened=[at])
    world.tick(cases.AFTER_ANSWER_EVERY_S + 1)
    world.tick()
    assert "закрыта без" in world.raised()[0]["body"] and len(world.slack.texts) == 2


def test_the_same_trouble_after_an_answer_is_a_new_record(world):
    world.complain()
    world.close()
    world.tick()
    (first,) = world.raised()
    first["state"] = "CLOSED"  # the coordinator took it
    world.gh.say(world.issue, "hh-reply: Исправили.", at=1)
    world.tick()
    assert world.slack.texts[-1] == "Исправили."
    world.gh.reopen(world.issue, at=60)
    world.shut(world.issue)
    world.tick(cases.AFTER_ANSWER_EVERY_S + 1)
    world.tick()
    assert len(world.raised()) == 2 and "закрыта без" in world.raised()[1]["body"]


def test_misses_counted_with_cases_off_do_not_create_again(world):
    world.gh.down.add("create")
    _by_ticket(world)
    world.gh.down.add("api")
    for _ in range(2):
        sayd.reconcile_tickets(world.store, world.gh, OFF, world.audit, poster=world.slack)
    world.gh.down.clear()
    for clean in range(3):
        assert world.gh.issues == {}, clean
        world.tick()
    assert len(world.gh.issues) == 1


def test_a_slow_github_ends_the_pass_and_the_rest_goes_first_next_time(world, monkeypatch):
    world.complain()
    world.complain("1797000200.000002", root="1797000200.000002", turn="T2")
    real, late, seen = world.gh.run, [0.0], []

    def slow(argv):
        if argv[:2] == ["issue", "view"]:
            late[0] += cases.PASS_BUDGET_S + 1
            seen.append(argv[2])
        return real(argv)
    world.gh.run = slow
    monkeypatch.setattr(cases.time, "monotonic", lambda: late[0])
    world.tick()
    assert seen == ["1"]
    world.tick()
    assert seen == ["1", "2"]


def test_disabled_or_unproven_handoff_only_says_it_is_recorded(world, monkeypatch):
    monkeypatch.setitem(ROUTES, "cases", {**ROUTES["cases"], "enabled": False})
    assert world.complain() == {"ok": True}
    assert world.slack.texts == [sayd.SITE_QUEUED_ACK] and world.gh.issues == {}


def _question(world, ts, text="Какой виджет?", root=ROOT):
    world.store.watch_settle([], {"channel": SITE, "ts": ts, "who": "U1", "summary": text,
                                  "permalink": sayd.message_link(SITE, ts), "route": "owner", "urgency": "today",
                                  "routed": True, "thread_ts": root}, now=time.time())
    world.store.route_set(SITE, ts, now=time.time(), status="waiting_owner")


@pytest.mark.parametrize("failure", ["lost", "reject", None])
@pytest.mark.parametrize("seen_open", [True, False])
def test_a_reopened_issue_needs_a_new_answer(world, seen_open, failure):
    world.complain()
    world.close("hh-reply: Исправили.")
    if failure:  # None: nobody looked before the reopening
        setattr(world.slack, failure, "Исправили.")
        world.tick()
    world.gh.reopen(world.issue, at=2)
    if seen_open:
        world.tick()
    world.slack.lost, world.slack.reject = "", False
    world.shut(world.issue)
    world.tick()
    assert "Исправили." not in world.slack.texts
    assert "закрыта без" in world.raised()[-1]["body"]
    world.gh.say(world.issue, "hh-reply: Теперь точно.", at=5)
    world.tick()
    assert world.slack.texts[-1] == "Теперь точно."


def test_unread_reopenings_hold_the_answer_and_are_raised_when_it_lasts(world):
    world.complain()
    world.tick()
    world.close("hh-reply: Исправили.")
    world.gh.down.add("events")
    world.tick()
    assert world.slack.texts == [sayd.SITE_DIGEST_ACK] and world.raised() == []
    world.tick(cases.WORKER_GRACE_S)
    assert "GitHub не отвечает" in world.raised()[0]["body"]
    world.gh.down.clear()
    world.tick()
    assert world.slack.texts[-1] == "Исправили."


def test_a_delivered_emoji_with_an_unknown_outcome_is_not_repeated(world):
    world.complain()
    world.close("hh-reply: ✅")
    world.slack.lose = True
    world.tick()
    world.tick()
    world.tick()
    assert world.slack.texts[1:] == ["✅"] and world.store.case(SITE, ROOT)["state"] == "closed"


def test_an_unfiled_complaint_never_reaches_the_digest(world):
    world.gh.down.add("create")
    world.complain()
    assert len(world.rows()) == 1 and world.store.watch_queue_items(undigested=True) == []


def test_a_new_reason_is_raised_at_once(world):
    world.complain()
    world.tick(cases.WORKER_GRACE_S + 1)
    assert "автоход ждёт" in world.raised()[0]["body"]
    world.close("hh-reply: Исправили.")
    world.slack.reject = True
    world.tick()
    assert "не уходит" in world.raised()[1]["body"]
    world.tick()
    assert len(world.raised()) == 2


class Web:
    """slack_sdk's surface under the real Slack guard."""

    def __init__(self, error):
        self.error = error

    def chat_postMessage(self, **kwargs):
        return {"ok": False, "error": self.error}

    def conversations_replies(self, **kwargs):
        return {"ok": True, "messages": []}


@pytest.mark.parametrize("error, passes", [("is_archived", 1), ("restricted_action", 1), ("internal_error", 2)])
def test_a_refusal_of_the_real_slack_client_reaches_the_coordinator(world, error, passes):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.loop._poster = RealSlack(Web(error), bot_user="UBOT")
    world.tick()
    for _ in range(passes - 1):  # not a known refusal: raised once it lasts
        assert world.raised() == []
        world.tick(cases.WORKER_GRACE_S)
    assert "не уходит" in world.raised()[0]["body"]
    assert world.store.case(SITE, ROOT)["state"] == "open"


def _case(world, thread, repo, issue):
    world.store.claim_ticket("C2", thread, repo, "safe", now=1)
    world.store.ticket_creating("C2", thread, now=1)
    world.store.ticket_created("C2", thread, issue, now=1)


def test_dead_issues_do_not_keep_the_others_waiting(world, monkeypatch):
    world.complain()
    for n in (1, 2):
        _case(world, f"{n}.0", "x/dead", n)
    world.gh.dead_repo = "x/dead"
    world.close("hh-reply: Исправили.")
    real, late = world.gh.run, [0.0]

    def slow(argv):
        late[0] += 40.0 if "x/dead" in argv else 0.0
        return real(argv)
    world.gh.run = slow
    monkeypatch.setattr(cases.time, "monotonic", lambda: late[0])
    world.tick()
    world.tick()
    assert world.slack.texts[-1] == "Исправили."


def test_a_long_list_is_raised_in_parts_and_nothing_is_dropped(world):
    for n in range(1, 101):
        world.gh.issues[REPO, n] = {"state": "CLOSED", "assignees": [], "comments": [], "updatedAt": _iso(0),
                                    "body": "", "label": ""}
        _case(world, f"{n}.0", REPO, n)
    for _ in range(4):
        world.tick()
    listed = [line for i in world.raised() for line in i["body"].splitlines() if f"{REPO}#" in line]
    assert len(listed) == len(set(listed)) == 100


class StoringWeb:
    """Slack keeps the message, the client gets a timeout; replies come back with their blocks."""

    def __init__(self):
        self.messages = []

    def chat_postMessage(self, **kwargs):
        self.messages.append({"user": "UBOT", "text": kwargs["text"], "blocks": kwargs["blocks"]})
        raise TimeoutError

    def conversations_replies(self, **kwargs):
        return {"ok": True, "messages": [{"user": "U1", "text": "ждём"}, *self.messages]}


def test_the_real_client_finds_its_own_delivered_answer(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    web = StoringWeb()
    world.loop._poster = RealSlack(web, bot_user="UBOT")
    world.tick()
    assert world.store.case(SITE, ROOT)["state"] == "open"
    world.tick()
    assert [m["text"] for m in web.messages] == ["Исправили."]
    assert web.messages[0]["blocks"][0]["text"]["text"] == "Исправили."
    assert world.store.case(SITE, ROOT)["state"] == "closed"


def test_no_digest_sees_the_complaint_even_while_the_issue_is_being_filed(world):
    real, seen = world.gh.run, []

    def run(argv):
        if argv[:2] == ["issue", "create"]:
            seen.append((len(world.rows()), world.store.watch_queue_items(undigested=True)))
        return real(argv)
    world.gh.run = run
    world.complain()
    assert seen == [(1, [])]


def test_a_handoff_no_case_takes_goes_back_to_the_digest(world):
    world.admit(ROOT)
    world.store.claim_ticket(SITE, ROOT, REPO, "safe", now=1)
    world.store.ticket_creating(SITE, ROOT, now=2)
    world.store.ticket_failed(SITE, ROOT, "ambiguous-marker", now=3)
    assert world.complain("1797000200.000002") == {"ok": True}
    assert world.slack.texts == [sayd.SITE_QUEUED_ACK]
    assert len(world.store.watch_queue_items(undigested=True)) == 1


def test_a_rejected_ack_keeps_one_issue_and_is_said_later(world):
    reply_ts = "1797000200.000002"
    world.slack.reject = True
    assert world.complain(reply_ts) == {"ok": False}
    world.slack.reject = False
    world.tick(cases.IN_FLIGHT_S + 1)
    world.tick()
    assert [r for r, _ in world.gh.issues].count(REPO) == 1
    assert world.store.case(SITE, reply_ts) is None
    assert world.slack.texts == [cases.ACK_LATE_TEXT]


def test_a_late_ack_waits_for_a_pass_that_reads_the_issue(world):
    world.slack.reject = True
    world.complain()
    world.slack.reject = False
    world.gh.down.add("view")  # the issue is unreadable: GitHub answers nothing
    world.tick(cases.IN_FLIGHT_S + 1)
    assert world.slack.texts == [] and world.store.case(SITE, ROOT)["ack_due"] == 1
    world.gh.down.clear()
    world.tick()  # the first pass that reads the issue says the owed ack
    assert world.slack.texts == [cases.ACK_LATE_TEXT]


def test_an_issue_without_its_label_is_still_found(world):
    real = world.gh.run

    def run(argv):
        result = real(argv)
        if argv[:2] == ["issue", "create"]:  # filed, but the client timed out and a person took the label off
            world.issue["label"] = ""
            return {"exit": 124, "stdout": b"", "stderr": b"", "timeout": True}
        return result
    world.gh.run = run
    world.complain()
    for _ in range(4):
        world.tick()
    assert [r for r, _ in world.gh.issues].count(REPO) == 1
    assert world.store.ticket_row(SITE, ROOT)["state"] == "created"




def test_a_waiting_question_of_the_thread_outlives_the_complaint(world):
    ts = "1797000300.000001"
    _question(world, ts)
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    assert world.slack.texts[-1] == "Исправили."
    assert [row["ts"] for row in world.rows()] == [ts]


def test_unread_tickets_take_turns_and_do_not_hold_the_listener(world, monkeypatch):
    late, asked = [0.0], []
    monkeypatch.setattr(sayd.time, "monotonic", lambda: late[0])
    for n in (1, 2, 3):
        world.store.claim_ticket("C2", f"{n}.0", REPO, "safe", now=n)
        world.store.ticket_creating("C2", f"{n}.0", now=n)

    def run(argv):
        late[0] += 40.0
        return {"exit": 124, "stdout": b"", "stderr": b"", "timeout": True}
    world.gh.run = run
    real = sayd._own_issues
    monkeypatch.setattr(sayd, "_own_issues", lambda gh, row: asked.append(row["thread_ts"]) or real(gh, row))
    for _ in range(2):
        sayd.reconcile_tickets(world.store, world.gh, ROUTES, world.audit, poster=world.slack)
    assert asked == ["1.0", "2.0", "3.0", "1.0"]


def _broken(monkeypatch):
    monkeypatch.setattr(sayd, "open_site_case", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))


def test_a_first_complaint_no_case_takes_goes_to_the_digest(world, monkeypatch):
    _broken(monkeypatch)
    world.complain()
    world.tick()
    assert world.store.watch_unsent_items(max_attempts=9) == []
    world.tick(after=cases.WORKER_GRACE_S)
    assert [r["ts"] for r in world.store.watch_unsent_items(max_attempts=9)] == [ROOT]


def test_an_unreported_work_result_outlives_the_case(world):
    world.complain()
    row = {"channel": SITE, "ts": f"{ROOT}-no-change", "who": "", "summary": "итог", "permalink": "p",
           "route": "owner", "urgency": "today"}
    world.store.watch_enqueue_item(row, now=time.time())
    world.close("hh-reply: Исправили.")
    world.tick()
    assert [r["ts"] for r in world.rows()] == [row["ts"]]
    world.store.watch_mark_sent([(SITE, row["ts"])], kind="digest", now=time.time())
    world.tick()
    assert world.rows() == []


def test_a_refused_first_ack_does_not_reopen_a_closed_issue(world):
    world.slack.reject = True
    world.complain()
    world.slack.reject = False
    world.shut(world.issue)
    world.tick()
    assert world.issue["state"] == "CLOSED" and world.issue["comments"] == []
    assert "закрыта без" in world.raised()[0]["body"]


LATER = "1797000200.000002"


def test_a_later_message_is_the_coordinators_own_row(world):
    world.complain()
    world.gh.calls.clear()
    assert world.complain(LATER, turn="T2") == {"ok": True}
    assert world.gh.calls == [] and world.slack.texts[-1] == sayd.SITE_QUEUED_ACK
    assert [r["ts"] for r in world.store.watch_queue_items(undigested=True)] == [LATER]
    world.close("hh-reply: Исправили.")
    world.tick()
    assert world.slack.texts[-1] == f"Исправили.\n\n{cases.LATER_TEXT}"
    assert [r["ts"] for r in world.rows()] == [LATER]
    world.store.watch_mark_sent([(SITE, LATER)], kind="digest", now=time.time())
    world.tick()
    assert [r["ts"] for r in world.rows()] == [LATER]  # its own answer is not this one


@pytest.mark.parametrize("heals, waited, answered", [
    ("before the second", cases.IN_FLIGHT_S + 1, LATER),  # the second complaint files the case itself
    ("after both", cases.IN_FLIGHT_S + 1, ROOT),
    ("after both", cases.WORKER_GRACE_S + 60, ROOT),  # the rows are back with the digest by then
])
def test_an_answer_closes_only_the_complaint_its_issue_was_filed_for(world, monkeypatch, heals, waited, answered):
    with monkeypatch.context() as broken:
        broken.setattr(world.store, "claim_ticket", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db busy")))
        assert world.complain() == {"ok": True}
        assert world.store.ticket_row(SITE, ROOT) is None
        if heals == "after both":
            assert world.complain(LATER, turn="T2") == {"ok": True}
    if heals == "before the second":
        assert world.complain(LATER, turn="T2") == {"ok": True}
    world.tick(waited)
    other = ROOT if answered == LATER else LATER
    assert world.store.case(SITE, ROOT)["trigger_ts"] == answered
    if waited < cases.WORKER_GRACE_S:  # else the digest has said it already
        assert [r["ts"] for r in world.store.watch_queue_items(undigested=True)] == [other]
    item = world.store.work_item(SITE, ROOT)
    assert item["state"] == "queued"
    staff = [{"type": "message", "user": "U1", "ts": ts, "text": text}
             for ts, text in ((ROOT, "Сломан фильтр"), (LATER, "Не работает оплата"))]
    dispatcher = types.SimpleNamespace(_store=world.store, _bot_user="UBOT",
                                       _replies=lambda *a: {"ok": True, "messages": staff})
    told = workrun.WorkDispatcher._complaint(dispatcher, item).decode()  # the worker fixes what the answer is about
    assert ("Жалоба: Сломан фильтр" in told) is (answered == ROOT)
    assert ("Жалоба: Не работает оплата" in told) is (answered == LATER)
    assert workrun.WorkDispatcher._provenance_failure(dispatcher, item) is None
    world.close("hh-reply: Исправили.")
    world.tick()
    assert world.slack.texts[-1] == f"Исправили.\n\n{cases.LATER_TEXT}"
    assert [r["ts"] for r in world.rows()] == [other]


def test_a_late_ack_whose_mark_was_not_saved_is_not_said_again(world, monkeypatch):
    world.slack.reject = True
    world.complain()
    world.slack.reject = False
    real = world.store.case_set

    def broken(*key, **values):
        if values.get("ack_due") == 0:
            raise RuntimeError("db busy")
        return real(*key, **values)
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "case_set", broken)
        world.tick(cases.IN_FLIGHT_S + 1)
    assert world.store.case(SITE, ROOT)["ack_due"] == 1
    world.tick()
    assert world.slack.texts == [cases.ACK_LATE_TEXT] and world.store.case(SITE, ROOT)["ack_due"] == 0


def _claim_falls(monkeypatch, store):
    monkeypatch.setattr(store, "claim_ticket", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db busy")))


def test_an_issue_filed_for_the_second_complaint_links_that_complaint(world, monkeypatch):
    with monkeypatch.context() as broken:
        _claim_falls(broken, world.store)
        assert world.complain() == {"ok": True}  # the first complaint's claim falls: no case yet
    assert world.complain(LATER, turn="T2") == {"ok": True}  # the second complaint files the case
    assert f"Ссылка: {sayd.message_link(SITE, LATER)}" in world.issue["body"]
    assert sayd.message_link(SITE, ROOT) not in world.issue["body"]  # not the thread's first complaint


def test_an_issue_filed_for_the_second_complaint_is_still_adopted(world, monkeypatch):
    with monkeypatch.context() as broken:
        _claim_falls(broken, world.store)
        world.complain()
    monkeypatch.setattr(sayd, "_issue_number_from_create", lambda _out: None)  # the create answer was lost
    assert world.complain(LATER, turn="T2") == {"ok": True}
    for _ in range(2):
        world.tick()
    row = world.store.ticket_row(SITE, ROOT)
    assert row["state"] == "created" and row["issue"] is not None  # adopted by the body it was written with


def test_a_second_complaint_is_not_promised_a_task_filed_for_the_first(world, monkeypatch):
    # The adoption timer files the first complaint's case between the second complaint's queue row
    # and its case opening; the second's watch_carry write then fails.
    with monkeypatch.context() as broken:
        _claim_falls(broken, world.store)
        assert world.complain() == {"ok": True}
        assert world.store.ticket_row(SITE, ROOT) is None
    real_open, real_carry = sayd.open_site_case, world.store.watch_carry

    def carry_breaks(channel, ts, carried, *, now):
        if ts == LATER and not carried:
            raise sqlite3.OperationalError("db busy")
        return real_carry(channel, ts, carried, now=now)

    def timer_first(store, gh, routes, audit, poster, channel, thread_ts, trigger_ts, **kw):
        if trigger_ts == LATER:  # the timer: the first complaint's row gets its case
            real_open(store, gh, routes, audit, poster, channel, thread_ts, ROOT)
            monkeypatch.setattr(store, "watch_carry", carry_breaks)
        return real_open(store, gh, routes, audit, poster, channel, thread_ts, trigger_ts, **kw)

    monkeypatch.setattr(sayd, "open_site_case", timer_first)
    assert world.complain(LATER, turn="T2") == {"ok": True}
    assert world.slack.texts[-1] == sayd.SITE_QUEUED_ACK  # no promise of a task filed for the first complaint
    assert world.slack.texts.count(sayd.SITE_PENDING_ACK) == 1  # only the first complaint's own, kept by its case
    assert [r["ts"] for r in world.store.watch_unsent_items(max_attempts=5)] == [LATER]  # the coordinator's own row


def test_a_first_complaint_whose_place_the_next_takes_was_promised_no_task(world, monkeypatch):
    with monkeypatch.context() as broken:
        _claim_falls(broken, world.store)
        assert world.complain() == {"ok": True}
        assert "адач" not in world.slack.texts[-1]  # the claim fell: whether a task follows is not known
    assert world.complain(LATER, turn="T2") == {"ok": True}  # the next complaint takes the slot
    assert world.slack.texts == [sayd.SITE_PENDING_ACK, sayd.SITE_DIGEST_ACK]
    world.tick(cases.IN_FLIGHT_S + 1)
    assert [r["ts"] for r in world.store.watch_unsent_items(max_attempts=5)] == [ROOT]  # the coordinator's own row


def test_an_issue_filed_with_the_old_link_is_found_and_not_filed_again():
    row = {**OURS_ROW, "trigger_ts": LATER}
    old = {"number": 7, "title": sayd._ticket_title(row), "body": sayd._ticket_body(OURS_ROW, cases=True)}
    new = {**old, "number": 8, "body": sayd._ticket_body(row, cases=True)}
    assert old["body"] != new["body"]
    assert sayd._page_matches([old], row) == [7] and sayd._page_matches([new], row) == [8]


def test_a_complaint_recorded_without_its_thread_is_not_closed_by_another_answer(world):
    world.store.watch_enqueue_item({"channel": SITE, "ts": ROOT, "who": "", "summary": "жалоба", "permalink": "p",
                                    "route": "owner", "urgency": "later"}, now=world.clock - 60)  # no handoff names it
    world.complain(LATER)
    world.close("hh-reply: Исправили.")
    world.tick()
    assert [r["ts"] for r in world.rows()] == [ROOT]


def test_a_database_without_the_filed_complaint_opens_and_keeps_the_old_rule(world, tmp_path):
    world.complain()
    with world.store._lock, world.store._db:
        world.store._db.execute("ALTER TABLE cases DROP COLUMN trigger_ts")
    old = store_mod.Store(tmp_path / "state.db")
    assert old.case(SITE, ROOT)["trigger_ts"] is None
    old.case_set(SITE, ROOT, state="closed")
    old.close_settled_watch_rows()
    assert old.watch_queue_items() == []


def test_a_complaint_written_as_a_reply_is_closed_while_a_later_one_stays(world):
    third = "1797000300.000002"
    world.complain(LATER)  # the complaint itself answers somebody's message: its row is not the thread's root
    world.complain(third, turn="T2")
    world.close("hh-reply: Исправили.")
    world.tick(cases.IN_FLIGHT_S + 1)
    world.tick()
    assert [r["ts"] for r in world.rows()] == [third]


def test_a_message_after_the_answer_touches_neither_issue_nor_case(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    world.gh.calls.clear()
    world.complain(LATER, turn="T2")
    world.tick()
    assert world.gh.calls == [] and world.store.case(SITE, ROOT)["state"] == "closed"
    assert world.slack.texts[1:] == ["Исправили.", sayd.SITE_QUEUED_ACK]
    assert [r["ts"] for r in world.store.watch_queue_items(undigested=True)] == [LATER]


def test_the_same_words_after_a_reopening_are_a_new_answer(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.slack.lost = "Исправили."
    world.tick()
    world.gh.reopen(world.issue, at=2)
    world.gh.say(world.issue, "hh-reply: Исправили.", at=5)
    world.shut(world.issue)
    world.slack.lost = ""
    world.tick()
    assert world.slack.texts.count("Исправили.") == 1
    assert world.store.case(SITE, ROOT)["state"] == "closed"


def test_an_answer_too_long_for_one_post_is_raised_not_cut(world):
    world.complain()
    world.close("hh-reply: " + "шаг " * 800)
    world.tick()
    assert len(world.slack.posts) == 1 and "нужен короче" in world.raised()[0]["body"]
    world.gh.say(world.issue, "hh-reply: Коротко.", at=2)
    world.tick()
    assert world.slack.texts[-1] == "Коротко."


@pytest.mark.parametrize("ack_refused", [False, True])
def test_a_message_between_a_refused_answer_and_its_retry_is_not_called_fixed(world, ack_refused):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.slack.reject = True
    world.tick()
    world.slack.reject = ack_refused
    world.complain(LATER, turn="T2")
    world.slack.reject = False
    world.tick()
    assert world.slack.texts[-1] == f"Исправили.\n\n{cases.LATER_TEXT}"
    assert LATER in [r["ts"] for r in world.store.watch_queue_items(undigested=True)]


def test_the_case_follows_the_ticket_of_another_repo(world, monkeypatch):
    real = world.store.claim_ticket
    monkeypatch.setattr(world.store, "claim_ticket", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    world.complain()  # the row is written, the ticket is not
    monkeypatch.setattr(world.store, "claim_ticket", real)
    _by_ticket(world, inbox.DEFAULT_REPO, admit=False)
    world.tick()
    case = world.store.case(SITE, ROOT)
    assert (case["repo"], case["issue"]) == (inbox.DEFAULT_REPO, 1)
    assert [r for r, _ in world.gh.issues] == [inbox.DEFAULT_REPO]


def test_an_endless_issue_list_stops_at_the_budget_and_proves_nothing(world, monkeypatch):
    late, pages = [0.0], []
    monkeypatch.setattr(sayd.time, "monotonic", lambda: late[0])

    def page(gh, endpoint, number, size):
        pages.append(number)
        late[0] += 40.0
        return [{"number": n + 1, "body": "x"} for n in range(size)]
    monkeypatch.setattr(sayd, "_issue_page", page)
    assert sayd._own_issues(world.gh, {**OURS_ROW, "claimed_at": 1.0}) is None
    assert pages == [1, 2]


def test_a_ticket_older_than_the_table_knows_its_later_message(world):
    world.complain()
    world.complain(LATER, turn="T2")
    with world.store._lock, world.store._db:
        world.store._db.execute("DELETE FROM cases")
    world.close("hh-reply: Исправили.")
    world.tick()
    assert world.slack.texts[-1] == f"Исправили.\n\n{cases.LATER_TEXT}"


def test_two_answers_of_the_same_second_are_two_answers(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.slack.reject = True
    world.tick()
    world.slack.reject = False
    world.issue["comments"].append({**world.issue["comments"][-1], "id": "IC_x", "body": "hh-reply: Нет, ещё чиним."})
    world.tick()
    assert world.slack.texts[1:] == ["Нет, ещё чиним."]


def test_masking_does_not_make_a_long_answer_short(world):
    world.complain()
    text = "номер 4111 1111 1111 1111 " + "ш" * (sayd.CASE_REPLY_LIMIT - 20)
    world.close(f"hh-reply: {text}")
    world.tick()
    assert len(world.slack.posts) == 1 and "нужен короче" in world.raised()[0]["body"]


def test_a_revived_old_ticket_knows_its_later_message(world):
    world.admit(ROOT)
    world.store.claim_ticket(SITE, ROOT, REPO, "safe", now=time.time() - 60)
    world.store.ticket_creating(SITE, ROOT, now=2)
    world.store.ticket_failed(SITE, ROOT, "uncertain-not-found", now=3)
    world.complain(LATER, turn="T2")
    with world.store._lock, world.store._db:  # all of it before the cases table existed
        world.store._db.execute("DELETE FROM cases")
    for _ in range(3):
        world.tick()
    world.close("hh-reply: Исправили.")
    world.tick()
    assert world.slack.texts[-1] == f"Исправили.\n\n{cases.LATER_TEXT}"


@pytest.mark.parametrize("stopped", [False, True])
def test_a_promised_ack_is_owed_until_slack_took_it(world, monkeypatch, stopped):
    world.gh.down.add("create")
    world.complain()
    world.gh.down.clear()
    if stopped:
        monkeypatch.setattr(world.slack, "post", lambda *a, **k: (_ for _ in ()).throw(Stop()))
        with pytest.raises(Stop):
            for _ in range(4):
                world.tick()
        monkeypatch.undo()
    else:
        world.slack.reject = True
        for _ in range(4):
            world.tick()
        world.slack.reject = False
    world.tick()
    world.tick()
    assert world.slack.texts == [sayd.SITE_PENDING_ACK, cases.ACK_LATE_TEXT]


def test_a_persons_issue_that_only_mentions_the_thread_is_not_ours(world):
    world.gh.issues[REPO, 1] = {"state": "CLOSED", "assignees": [], "comments": [], "updatedAt": _iso(0), "label": "",
                                "body": "", "title": f"{sayd.TICKET_LABEL}: разбор второй жалобы {SITE}/{ROOT}"}
    world.gh.say(world.gh.issues[REPO, 1], "hh-reply: Чужой ответ.")
    world.gh.down.add("create")
    world.complain()
    world.gh.down.clear()
    for _ in range(4):
        world.tick()
    assert world.store.ticket_row(SITE, ROOT)["issue"] == 2
    assert not any("Чужой" in text for text in world.slack.texts)


def test_an_unfiled_case_without_a_link_is_named(world):
    world.gh.down.add("create")
    world.store.claim_ticket("D1", "10.0", REPO, "safe", now=time.time())
    world.tick(cases.NO_ISSUE_GRACE_S + 1)
    world.gh.down.clear()
    world.inbox.drain()
    assert "D1/10.0" in world.raised()[0]["body"]


@pytest.mark.parametrize("seen_open", [True, False])
def test_a_fix_that_did_not_help_gets_a_second_answer(world, seen_open):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    assert world.store.case(SITE, ROOT)["state"] == "closed"
    world.gh.reopen(world.issue, at=cases.POLL_S + 60)
    if seen_open:
        world.tick(cases.AFTER_ANSWER_EVERY_S)
        assert world.store.case(SITE, ROOT)["state"] == "open"
    world.shut(world.issue)
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert world.slack.texts.count("Исправили.") == 1  # the old one is spent
    assert "закрыта без" in world.raised()[-1]["body"]
    world.gh.say(world.issue, "hh-reply: Теперь точно.", at=2 * cases.AFTER_ANSWER_EVERY_S + 900)
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert world.slack.texts[1:] == ["Исправили.", "Теперь точно."]
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert len(world.slack.texts) == 3 and world.store.case(SITE, ROOT)["state"] == "closed"


def test_an_answered_case_is_not_watched_forever_nor_every_pass(world):
    world.complain()
    world.close("hh-reply: -")
    world.tick()
    world.gh.calls.clear()
    for _ in range(3):
        world.tick()
    assert world.gh.calls == []
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert len(world.gh.calls) == 1 and world.store.case(SITE, ROOT)["state"] == "closed"
    world.tick(cases.AFTER_ANSWER_S)  # the look that ends the watch
    assert len(world.gh.calls) == 2
    world.tick(cases.AFTER_ANSWER_S)
    assert len(world.gh.calls) == 2


def test_an_issue_rewritten_for_another_thread_before_github_answered_stays_with_it(world):
    other = "1797000200.000002"
    world.admit(other)
    world.store.claim_ticket(SITE, other, REPO, "safe", now=world.clock)
    world.store.ticket_creating(SITE, other, now=world.clock)
    world.store.ticket_uncertain(SITE, other, now=world.clock)
    real = world.gh.run

    def slow(argv):
        result = real(argv)
        if argv[:2] == ["issue", "create"]:
            world.gh.run = real
            world.issue.update(title=THEIRS, body=sayd._ticket_body({**OURS_ROW, "thread_ts": other}, cases=True))
            with sayd.ticket_thread_lock(SITE, other):  # the retry timer, on its own thread
                sayd._settle_ticket(world.store, world.gh, world.store.ticket_row(SITE, other), ROUTES,
                                    world.audit, world.slack)
        return result
    world.gh.run = slow
    world.complain()
    assert world.store.ticket_row(SITE, other)["state"] == "created"
    assert world.store.ticket_row(SITE, ROOT)["issue"] is None and world.store.work_item(SITE, ROOT) is None
    for _ in range(4):
        world.tick()
    mine, theirs = (world.store.ticket_row(SITE, root) for root in (ROOT, other))
    assert mine["state"] == theirs["state"] == "created" and mine["issue"] != theirs["issue"]


@pytest.mark.parametrize("routes", [OFF, ROUTES])
def test_a_digest_seen_before_our_issue_does_not_end_the_search(world, routes):
    world.gh.issues[(REPO, 50)] = {"body": f"{LINK}\n{FOREIGN}", "title": "Разбор за неделю", "label": ""}
    world.admit(ROOT)
    world.store.claim_ticket(SITE, ROOT, REPO, "safe", now=world.clock)
    world.store.ticket_creating(SITE, ROOT, now=world.clock)
    world.store.ticket_uncertain(SITE, ROOT, now=world.clock)
    for _ in range(2):
        sayd.reconcile_tickets(world.store, world.gh, routes, world.audit, poster=world.slack)
    assert world.store.ticket_row(SITE, ROOT)["state"] == "uncertain"
    world.gh.issues[(REPO, 51)] = {"body": WRITTEN, "title": MINE, "label": ""}
    sayd.reconcile_tickets(world.store, world.gh, routes, world.audit, poster=world.slack)
    assert world.store.ticket_row(SITE, ROOT)["issue"] == 51


def test_two_threads_named_by_a_mixed_up_issue_get_their_own_and_no_foreign_answer(world):
    """The lost issue of ROOT was retitled for a thread that has not complained yet."""
    other = "1797000200.000002"
    _create_unheard(world)
    world.issue["title"] = THEIRS
    world.complain(other, root=other, turn="T2")
    mixed, theirs = [n for (repo, n) in world.gh.issues if repo == REPO]
    world.close("hh-reply: Неизвестно чей.")
    world.gh.say(world.gh.issues[REPO, theirs], "hh-reply: Ответ второму.", at=1)
    world.shut(world.gh.issues[REPO, theirs])
    for _ in range(6):
        world.tick()
    assert world.store.ticket_row(SITE, other)["issue"] == theirs
    assert world.store.ticket_row(SITE, ROOT)["issue"] not in (None, mixed, theirs)
    assert not any("Неизвестно чей" in post[2] for post in world.slack.posts)
    assert [post[1] for post in world.slack.posts if "Ответ второму" in post[2]] == [other]


def test_an_issue_tied_to_two_threads_before_this_module_answers_neither(world):
    other = "1797000200.000002"
    world.complain()
    world.admit(other)
    world.store.claim_ticket(SITE, other, REPO, "safe", now=world.clock)
    world.store.ticket_creating(SITE, other, now=world.clock)
    (number,) = [n for (repo, n) in world.gh.issues if repo == REPO]
    with world.store._lock, world.store._db:  # the store itself no longer lets it happen
        world.store._db.execute("UPDATE tickets SET state = 'created', issue = ? WHERE thread_ts = ?", (number, other))
    world.close("hh-reply: Кому из двоих?")
    for _ in range(3):
        world.tick()
    assert not any("Кому" in text for text in world.slack.texts)
    assert cases.SHARED_WHY in world.raised()[0]["body"]


def test_letter_case_of_a_repository_does_not_free_a_tied_issue(world):
    world.complain()
    number = world.store.ticket_row(SITE, ROOT)["issue"]
    for repo in (REPO, REPO.upper(), REPO.lower()):
        assert world.store.issue_of_another_thread(repo, number, SITE, "1797000200.000002")
        assert not world.store.issue_of_another_thread(repo, number, SITE, ROOT)


def test_a_stop_in_the_look_that_ends_the_watch_loses_nothing(world, monkeypatch):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    world.gh.reopen(world.issue, at=60)
    real = world.store.case_set

    def stop(channel, thread_ts, **values):
        if values.get("state") == "open":
            raise Stop
        real(channel, thread_ts, **values)
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "case_set", stop)
        with pytest.raises(Stop):
            world.tick(cases.AFTER_ANSWER_S + 60)
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert world.store.case(SITE, ROOT)["state"] == "open" and world.raised()


@pytest.mark.parametrize("closed_again", [False, True])
def test_a_reopening_in_the_last_watched_hour_is_not_missed(world, closed_again):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    world.tick(cases.AFTER_ANSWER_S - 3600)  # the last look inside the watched time
    assert world.store.case(SITE, ROOT)["state"] == "closed"
    world.gh.reopen(world.issue, at=1800)
    if closed_again:
        world.shut(world.issue)
    world.gh.down.add("view")
    world.tick(cases.AFTER_ANSWER_EVERY_S + 60)  # past the watch, and GitHub does not answer
    assert world.store.case(SITE, ROOT)["state"] == "closed"
    world.gh.down.clear()
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert world.store.case(SITE, ROOT)["state"] == "open"
    assert world.raised()


def test_a_failed_claim_promises_a_retry_and_keeps_the_promise(world, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "claim_ticket", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
        world.complain()
    assert world.slack.texts == [sayd.SITE_PENDING_ACK]
    world.tick()
    world.tick()
    assert world.slack.texts == [sayd.SITE_PENDING_ACK, cases.ACK_LATE_TEXT]
    assert world.store.work_item(SITE, ROOT)["state"] == "queued"  # not backlog


def test_the_loop_does_not_say_what_the_request_is_saying(world, monkeypatch):
    real = world.slack.post_thread

    def slow(*args, **kwargs):  # a pass falls between the issue and its ack
        monkeypatch.setattr(world.slack, "post_thread", real)
        world.loop.tick()
        real(*args, **kwargs)
    monkeypatch.setattr(world.slack, "post_thread", slow)
    world.complain()
    world.tick()
    assert world.slack.texts == [sayd.SITE_DIGEST_ACK]


def test_slow_open_cases_do_not_keep_an_answered_one_from_its_second_answer(world, monkeypatch):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    for n in (1, 2):
        _case(world, f"{n}.0", "x/dead", n)
    world.gh.dead_repo = "x/dead"
    world.gh.say(world.issue, "hh-reply: Теперь точно.", at=cases.POLL_S + 60)
    real, late = world.gh.run, [0.0]

    def run(argv):
        late[0] += 32.0 if "x/dead" in argv else 0.0
        return real(argv)
    world.gh.run = run
    monkeypatch.setattr(cases.time, "monotonic", lambda: late[0])
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert world.slack.texts[-1] == "Теперь точно."


def test_a_reopening_before_the_answer_does_not_send_it_twice(world):
    world.complain()
    world.shut(world.issue)
    world.gh.reopen(world.issue, at=60)  # GitHub's clock is a minute ahead of ours
    world.gh.say(world.issue, "hh-reply: Исправили.", at=90)
    world.shut(world.issue)
    world.loop.tick()
    assert world.slack.texts[-1] == "Исправили."
    for _ in range(3):
        world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert world.slack.texts.count("Исправили.") == 1
    assert world.store.case(SITE, ROOT)["state"] == "closed"


def test_a_reopening_closed_again_without_an_answer_is_raised(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    world.gh.reopen(world.issue, at=2)  # GitHub's clock is behind ours
    world.shut(world.issue)
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert "закрыта без" in world.raised()[-1]["body"] and world.slack.texts.count("Исправили.") == 1


def test_a_promised_ack_is_said_even_when_the_issue_was_closed_meanwhile(world):
    world.gh.down.add("create")
    world.complain()
    world.gh.down.clear()
    for _ in range(3):
        world.clock += cases.POLL_S
        sayd.reconcile_tickets(world.store, world.gh, ROUTES, world.audit, poster=world.slack)
    world.shut(world.issue)
    world.tick()
    assert world.slack.texts == [sayd.SITE_PENDING_ACK, cases.ACK_LATE_TEXT]
    assert "закрыта без" in world.raised()[0]["body"]


def test_a_withdrawn_second_answer_does_not_bring_the_first_one_back(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    world.gh.say(world.issue, "hh-reply: Ещё нет.", at=5)
    world.slack.reject = True
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    world.slack.reject = False
    world.issue["comments"].pop()
    world.tick()
    assert cases.TAKEN_BACK_WHY in world.raised()[-1]["body"]
    world.tick(cases.RAISE_EVERY_S)
    assert world.slack.texts[1:] == ["Исправили."] and world.store.case(SITE, ROOT)["state"] == "open"


def test_an_answer_of_unknown_outcome_is_not_repeated_after_a_withdrawn_one(world):
    world.complain()
    world.close("hh-reply: Первый.")
    world.slack.lose = True
    world.tick()
    world.slack.lose, world.slack.reject = False, True
    world.gh.say(world.issue, "hh-reply: Второй.", at=5)
    world.tick()
    world.issue["comments"].pop()
    world.slack.reject = False
    world.tick()
    assert world.slack.texts[1:] == ["Первый."] and world.store.case(SITE, ROOT)["state"] == "open"
    assert cases.TAKEN_BACK_WHY in world.raised()[-1]["body"]


@pytest.mark.parametrize("fault", ["lost", "reject"])
@pytest.mark.parametrize("taken_back", ["deleted", "prefix"])
def test_a_second_answer_lost_and_taken_back_is_raised_until_a_person_ends_it(world, fault, taken_back):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    world.gh.say(world.issue, "hh-reply: Ещё нет.", at=5)
    setattr(world.slack, fault, "Ещё нет" if fault == "lost" else True)
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    setattr(world.slack, fault, "" if fault == "lost" else False)
    if taken_back == "deleted":
        world.issue["comments"].pop()
    else:
        world.issue["comments"][-1].update(body="Ещё нет.", includesCreatedEdit=True)
    for _ in range(3):
        world.tick()
    assert world.slack.texts[1:] == ["Исправили."] and world.store.case(SITE, ROOT)["state"] == "open"
    assert [cases.TAKEN_BACK_WHY in i["body"] for i in world.raised()].count(True) == 1
    world.gh.say(world.issue, "hh-reply: -", at=9)
    world.tick()
    assert world.slack.texts[1:] == ["Исправили."] and world.store.case(SITE, ROOT)["state"] == "closed"


@pytest.mark.parametrize("fails", ["events", "second view", "stop"])
def test_a_second_answer_seen_before_a_failure_and_taken_back_is_raised(world, monkeypatch, fails):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    world.gh.say(world.issue, "hh-reply: Ещё нет.", at=5)
    if fails == "events":
        world.gh.down.add("events")
        world.tick(cases.AFTER_ANSWER_EVERY_S)
        world.gh.down.clear()
    elif fails == "second view":  # the look and the first read pass, the read right before the send does not
        real, seen = world.loop._view, []

        def view(case):
            seen.append(1)
            return real(case) if len(seen) < 3 else None
        monkeypatch.setattr(world.loop, "_view", view)
        world.tick(cases.AFTER_ANSWER_EVERY_S)
        monkeypatch.undo()
        assert len(seen) == 3
    else:  # right after the look noticed it, before the case is open again
        real_set = world.loop._set

        def stop(case, **values):
            if values.get("state") == "open":
                raise Stop
            real_set(case, **values)
        monkeypatch.setattr(world.loop, "_set", stop)
        with pytest.raises(Stop):
            world.tick(cases.AFTER_ANSWER_EVERY_S)
        monkeypatch.undo()
    monkeypatch.setattr(sayd, "TICKET_SEARCH_SPACING_S", 0.0)
    world.issue["comments"].pop()
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert world.slack.texts[1:] == ["Исправили."] and world.store.case(SITE, ROOT)["state"] == "open"
    assert cases.TAKEN_BACK_WHY in world.raised()[-1]["body"]


def test_an_older_answer_of_the_same_second_does_not_follow_the_withdrawn_newer(world):
    world.complain()
    world.close("hh-reply: Первый.", "hh-reply: Второй.")
    world.issue["comments"][1]["createdAt"] = world.issue["comments"][0]["createdAt"]
    world.tick()
    world.issue["comments"].pop()
    for _ in range(3):
        world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert world.slack.texts[1:] == ["Второй."]


def test_an_owed_ack_is_said_while_the_answer_cannot_go(world):
    world.slack.reject = True
    world.complain()
    world.slack.reject = False
    world.close("hh-reply: " + "шаг " * 800)
    world.tick()
    assert world.slack.texts == [cases.ACK_LATE_TEXT] and "нужен короче" in world.raised()[0]["body"]


def test_a_refused_answer_is_replaced_by_the_newest_comment(world):
    world.complain()
    world.close("hh-reply: Коротко.")
    world.slack.reject = True
    world.tick()
    world.slack.reject = False
    world.gh.say(world.issue, "hh-reply: " + "шаг " * 800, at=3)
    world.tick()
    assert "нужен короче" in world.raised()[-1]["body"]
    world.gh.say(world.issue, "hh-reply: Как теперь.", at=5)
    world.tick()
    assert world.slack.texts[1:] == ["Как теперь."]


@pytest.mark.parametrize("stop", [False, True])
def test_a_withdrawn_answer_of_unknown_outcome_does_not_bring_the_older_one(world, monkeypatch, stop):
    world.complain()
    world.close("hh-reply: Исправили.", "hh-reply: Ошиблись, пока нет.")
    if stop:
        real = world.slack.post

        def post(*args, **kwargs):
            real(*args, **kwargs)
            raise Stop
        monkeypatch.setattr(world.slack, "post", post)
        with pytest.raises(Stop):
            world.tick()
        monkeypatch.undo()
    else:
        world.slack.lose = True
        world.tick()
        world.slack.lose = False
    world.issue["comments"].pop()
    world.tick()
    assert world.slack.texts[1:] == ["Ошиблись, пока нет."]


def test_a_refused_newer_answer_leaves_the_older_one_valid_when_withdrawn(world):
    world.complain()
    world.close("hh-reply: Исправили.", "hh-reply: Лишнее.")
    world.slack.reject = True
    world.tick()
    world.slack.reject = False
    world.issue["comments"].pop()
    world.tick()
    assert world.slack.texts[1:] == ["Исправили."]


@pytest.mark.parametrize("withdrawn", [False, True])
@pytest.mark.parametrize("stop", [False, True])
def test_no_late_ack_after_an_answer_that_may_have_arrived(world, monkeypatch, stop, withdrawn):
    world.slack.reject = True
    world.complain()
    world.slack.reject = False
    world.close("hh-reply: Исправили.")
    if stop:
        real = world.slack.post

        def post(*args, **kwargs):
            real(*args, **kwargs)
            raise Stop
        monkeypatch.setattr(world.slack, "post", post)
        with pytest.raises(Stop):
            world.tick()
        monkeypatch.undo()
    else:
        world.slack.lose = True
        world.tick()
        world.slack.lose = False
    if withdrawn:
        world.issue["comments"].pop()
    world.tick()
    world.tick()
    assert world.slack.texts == ["Исправили."]


def test_an_unread_thread_sends_nothing_and_is_raised(world, monkeypatch):
    world.complain()
    world.close("hh-reply: Исправили.", "hh-reply: Лишнее.")
    world.slack.lost = "Лишнее"
    world.tick()
    world.slack.lost = ""

    def down(*args):
        raise SlackError()
    monkeypatch.setattr(world.slack, "has_block", down)
    world.tick()
    assert len(world.slack.texts) == 1 and world.raised() == []
    world.tick(cases.WORKER_GRACE_S + 1)
    assert "не уходит" in world.raised()[0]["body"]
    monkeypatch.undo()
    world.issue["comments"].pop()  # it never arrived, so the older one is the answer again
    world.tick()
    assert world.slack.texts[1:] == ["Исправили."]


def test_an_older_comment_made_an_answer_again_is_not_sent_after_a_newer_one(world):
    world.complain()
    world.close("hh-reply: Первый.")
    world.issue["comments"][0]["body"] = "Первый."
    world.issue["comments"][0]["includesCreatedEdit"] = True  # as GitHub does
    world.gh.say(world.issue, "hh-reply: Второй.", at=1)
    world.issue["comments"][1]["createdAt"] = world.issue["comments"][0]["createdAt"]  # the same second
    world.tick()
    world.issue["comments"].pop()
    world.issue["comments"][0]["body"] = "hh-reply: Первый."
    for _ in range(3):
        world.tick(cases.AFTER_ANSWER_EVERY_S + 1)
    assert world.slack.texts[1:] == ["Второй."] and world.store.case(SITE, ROOT)["state"] == "closed"


def test_a_reopening_that_cannot_be_read_is_raised(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    world.gh.reopen(world.issue, at=60)
    world.shut(world.issue)
    world.gh.down.add("events")
    for _ in range(4):
        world.tick(cases.AFTER_ANSWER_EVERY_S + 1)
    assert "GitHub не отвечает" in world.raised()[0]["body"]


def test_slack_and_github_failing_by_turns_are_raised_once(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.slack.lost = "Исправили"
    for n in range(60):
        world.gh.down = {"view"} if n % 2 else set()
        world.tick()
    assert len(world.raised()) == 1


def test_lasting_failure_to_read_the_reopenings_is_raised(world):
    world.complain()
    world.close("hh-reply: Исправили.")
    world.tick()
    world.gh.reopen(world.issue, at=60)
    world.tick(cases.AFTER_ANSWER_EVERY_S)
    assert world.store.case(SITE, ROOT)["state"] == "open"
    world.shut(world.issue)
    world.gh.down.add("events")
    world.tick()
    before = len(world.raised())
    for _ in range(3):
        world.tick(cases.WORKER_GRACE_S / 2)
    assert "GitHub не отвечает" in world.raised()[-1]["body"] and len(world.raised()) == before + 1


def test_a_row_written_before_a_ticket_of_another_turn_ends_with_its_case(world, monkeypatch):
    monkeypatch.setattr(sayd, "open_site_case", lambda *a, **k: (_ for _ in ()).throw(Stop()))
    with pytest.raises(Stop):
        world.complain()
    monkeypatch.undo()
    assert world.store.ticket_row(SITE, ROOT) is None
    world.store.watch_carry(SITE, ROOT, False, now=time.time())
    _by_ticket(world, admit=False)
    world.close("hh-reply: Готово.")
    world.tick()
    assert world.slack.texts[-1] == "Готово." and world.rows() == []


# --- a stop at every step ----------------------------------------------------
class Stop(BaseException):
    """The process is gone: no `except Exception` sees it."""


WRITES = ("claim_site_owner_handoff", "watch_enqueue_item", "claim_ticket", "ticket_creating",
          "ticket_created", "ticket_uncertain", "ticket_adoption_missed", "enqueue_work_item",
          "case_set", "watch_carry", "record_site_owner_handoff", "count_turn_post", "sync_cases",
          "release_carried_rows", "close_settled_watch_rows")


def _steps(world, stop_at):
    """Every store write, gh call and post is two steps: before it and after it."""
    count = [0]

    def step():
        count[0] += 1
        if count[0] == stop_at:
            raise Stop

    def wrap(owner, name):
        real = getattr(owner, name)

        def call(*args, **kwargs):
            step()
            result = real(*args, **kwargs)
            step()
            return result
        setattr(owner, name, call)
        return owner, name, real
    undo = [wrap(world.store, name) for name in WRITES] + [wrap(world.gh, "run"), wrap(world.slack, "post_thread")]

    def restore():
        for owner, name, real in undo:
            setattr(owner, name, real)
    return count, restore


def _backlog(world):
    world.admit(ROOT)
    world.store.claim_site_owner_handoff((SITE, ROOT, ROOT))
    world.store.watch_enqueue_item({"channel": SITE, "ts": ROOT, "who": "U1", "summary": "фильтр", "permalink": "p",
                                    "route": "owner", "urgency": "later"}, now=time.time() - 86400)
    world.store.watch_mark_sent([(SITE, ROOT)], kind="digest", now=time.time() - 80000)


def _by_ticket(world, repo=REPO, admit=True):
    if admit:
        world.admit(ROOT)
    world.store.open_turn("T5", "report", [[SITE, ROOT, "U1"]], now="2026-12-23", authority="report",
                          trigger_ts=ROOT, complaint="Не работает фильтр")
    sayd.handle_ticket(world.store, world.gh, ROUTES, "T5",
                       {"ticket_argv": ["create", "--slot", "1", "--repo", repo]}, world.audit, poster=world.slack)


def _checked_run(world, path, stop_at):
    """One complaint from start to answer with one stop on the way; returns the number of steps."""
    if path == "backlog":
        _backlog(world)
    if path == "claim fails":
        real_claim, world.store.claim_ticket = world.store.claim_ticket, lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError())
        world.complain()
        world.store.claim_ticket = real_claim
    count, restore = _steps(world, stop_at)

    def alive(action):
        try:
            action()
        except Stop:
            pass
    if path not in ("ticket", "backlog", "claim fails"):
        alive(world.complain)
    if path == "two":  # the same thread again, before anything was repaired
        alive(lambda: world.complain(LATER, turn="T2"))
    if path in ("ticket", "handoff, ticket"):
        alive(lambda: _by_ticket(world, admit=path == "ticket"))
    for _ in range(3):
        alive(world.tick)
        alive(lambda: sayd.sweep_work_orphans(world.store, ROUTES, world.audit))
    if world.store.ticket_row(SITE, ROOT) is None and not world.rows():
        restore()
        return count[0]  # stopped before anything was written: the turn itself failed
    for _ in range(3):
        alive(world.tick)
    issues = [i for (repo, _), i in world.gh.issues.items() if repo == REPO]
    assert len(issues) == 1
    assert all("фильтр" not in word for argv in world.gh.calls for word in argv)
    assert world.store.case(SITE, ROOT)["state"] == "open"
    sayd.sweep_work_orphans(world.store, ROUTES, world.audit)
    item = world.store.work_item(SITE, ROOT)
    assert (item["state"] == "queued") is (path != "backlog"), item
    # Whatever was promised or not said yet: staff knows it is handed over (an hh-ticket turn says it itself).
    if path not in ("ticket", "backlog", "handoff, ticket"):
        assert {sayd.SITE_DIGEST_ACK, cases.ACK_LATE_TEXT} & set(world.slack.texts), world.slack.texts
    world.close("hh-reply: Готово.")
    if path == "answer refused":
        world.slack.reject = True
        alive(world.tick)
        alive(lambda: world.complain(LATER, turn="T2"))
        world.slack.reject = False
    for _ in range(3):
        alive(world.tick)
    restore()
    world.tick()
    (answer,) = [text for text in world.slack.texts if text.startswith("Готово.")]
    case = world.store.case(SITE, ROOT)
    assert case["state"] == "closed"
    # What is still open is not what the issue was filed for: the digest shows it and the answer says so.
    left = world.rows()
    assert {row["ts"] for row in left} <= {ROOT, LATER} - {case["trigger_ts"] or ROOT}
    assert world.store.watch_queue_items(undigested=True) == left
    assert not left or path != "two" or cases.LATER_TEXT in answer
    return count[0]


@pytest.mark.parametrize("part", range(4))
@pytest.mark.parametrize("path", ["handoff", "ticket", "backlog", "two", "answer refused", "claim fails", "handoff, ticket"])
def test_a_stop_at_any_step_loses_and_doubles_nothing(tmp_path, path, part):
    store_mod.Store(tmp_path / "state.db")._db.close()  # one schema, copied for each run

    def run(stop_at):
        folder = tmp_path / str(stop_at)
        folder.mkdir()
        shutil.copy(tmp_path / "state.db", folder)
        world = World(folder)
        try:
            return _checked_run(world, path, stop_at)
        except AssertionError as exc:
            raise AssertionError(f"{path}, stop at step {stop_at}") from exc
    total = run(0)
    assert total > 40
    for stop_at in range(1 + part, total + 1, 4):
        run(stop_at)


# --- people and failures in any order ---
SEEDS = int(os.environ.get("HH_CASE_SEEDS", "240"))
EVENTS = ("say", "say", "withdraw", "hide", "show", "close", "close", "reopen", "tick", "tick", "tick", "hour", "stop",
          "reject", "lose", "lost", "thread down", "view down", "events down", "well", "well")


def _any_order(world, seed):
    rnd, log, said, made, faults = random.Random(seed), [], [0], {}, set()
    world.slack.reject = rnd.random() < 0.3
    world.complain()
    world.slack.reject = False
    issue, real_read = world.issue, world.slack.has_block

    def read(*args):
        if "thread down" in faults:
            raise SlackError()
        return real_read(*args)
    world.slack.has_block = read
    noticed, real_run = [], world.gh.run

    def run(argv):  # every answer the bot has read and not delivered yet, newest last
        result = real_run(argv)
        if argv[:2] == ["issue", "view"] and "comments" in argv[-1] and result["exit"] == 0:
            shown = [c["id"] for c in json.loads(result["stdout"])["comments"] if c["body"].startswith("hh-reply:")]
            if shown and int(shown[-1][3:]) > max((int(name.rsplit("_", 1)[1]) for name in sent()), default=0):
                noticed.append(f"hh-case-{shown[-1]}")
        return result
    world.gh.run = run

    def shift(same=False):
        world.clock += 0 if same else 2
        return world.clock - time.time()

    def sent():
        return [block["block_id"] for (_, message) in _messages(world) for block in message["blocks"]
                if block["block_id"] and block["block_id"] != sayd.CASE_ACK_BLOCK]

    def check():
        order = [int(name.rsplit("_", 1)[1]) for name in sent()]
        assert order == sorted(set(order)), ("doubled or older than the delivered one", order, log)
        texts = world.slack.texts
        first = next((n for n, text in enumerate(texts) if text.startswith("Ответ")), len(texts))
        assert not {sayd.SITE_DIGEST_ACK, cases.ACK_LATE_TEXT} & set(texts[first:]), (texts, log)
        assert len(texts) - len(order) <= 1, ("an ack said twice", texts, log)

    def do(event):
        if event == "say":
            said[0] += 1
            made[said[0]] = _iso(shift(same=rnd.random() < 0.3))
            issue["comments"].append({"id": f"IC_{said[0]}", "author": {"login": "Vostos007"},
                                      "body": f"hh-reply: Ответ {said[0]}.", "createdAt": made[said[0]],
                                      "includesCreatedEdit": False})
        elif event == "withdraw" and issue["comments"]:
            issue["comments"].pop()
        elif event in ("hide", "show") and issue["comments"]:  # the author edits a comment
            comment = rnd.choice(issue["comments"])
            comment["includesCreatedEdit"] = True
            comment["body"] = ("hh-reply: " if event == "show" else "") + comment["body"].removeprefix("hh-reply: ")
        elif event == "close":
            issue.update(state="CLOSED", updatedAt=_iso(shift()))
        elif event == "reopen":
            world.gh.reopen(issue, at=shift())
        elif event == "tick":
            world.tick()
        elif event == "hour":
            world.tick(cases.AFTER_ANSWER_EVERY_S)
        elif event == "stop":
            _, restore = _steps(world, rnd.randint(1, 25))
            try:
                world.tick()
            except Stop:
                pass
            finally:
                restore()
        elif event == "well":
            faults.clear()
        else:
            faults.add(event)
        world.slack.reject, world.slack.lose = "reject" in faults, "lose" in faults
        world.slack.lost = "Ответ" if "lost" in faults else ""
        world.gh.down = {name for name in ("view", "events") if f"{name} down" in faults}
    start = ["say", "say", "close"] if rnd.random() < 0.6 else []  # most stories have something to deliver
    if rnd.random() < 0.2:  # rare by chance: a second answer that did not arrive and was taken back
        start = ["say", "close", "tick", "say", rnd.choice(["lost", "reject", "events down", "thread down"]), "hour", rnd.choice(["withdraw", "hide"])]
    for event in start + rnd.choices(EVENTS, k=rnd.randint(6, 22)):
        log.append(event)
        do(event)
        check()
    def owed():
        """The issue is closed with an answer that stands, and neither it nor a later one has arrived."""
        shown = [comment for comment in issue["comments"] if comment["body"].startswith("hh-reply:")]
        if issue["state"] != "CLOSED" or not shown or \
                shown[-1]["createdAt"] <= max(issue.get("reopened", []), default=""):
            return False
        if shown[-1]["includesCreatedEdit"]:
            return False  # never sent; the end of the story checks that it is raised
        return max((int(name.rsplit("_", 1)[1]) for name in sent()), default=0) < int(shown[-1]["id"].rsplit("_", 1)[1])

    def reopened_since():
        last = max((int(name.rsplit("_", 1)[1]) for name in sent()), default=0)
        return bool(last) and max(issue.get("reopened", []), default="") > made[last]
    if rnd.random() < 0.3:  # the faults come and go for half a day: whoever waits for an answer is raised
        for n in range(140):
            for fault in ("lost", "reject", "thread down", "view down", "events down"):
                (faults.add if rnd.random() < 0.6 else faults.discard)(fault)
            do("tick")
            check()
        assert not (owed() or reopened_since()) or any(f"{REPO}#1:" in i["body"] for i in world.raised()), ("silent", log)
        assert len(world.raised()) <= 12, ("noisy", len(world.raised()), log)
    do("well")
    for _ in range(3):
        world.tick(cases.AFTER_ANSWER_EVERY_S + 1)
        check()
    assert not owed(), ("lost answer", log)
    case, reopened = world.store.case(SITE, ROOT), max(issue.get("reopened", []), default="")
    shown = [comment for comment in issue["comments"] if comment["body"].startswith("hh-reply:")]
    if issue["state"] == "CLOSED" and shown and shown[-1]["createdAt"] > reopened \
            and not shown[-1]["includesCreatedEdit"] and (not noticed or noticed[-1] in sent()):
        assert case["state"] == "closed", ("answered, still open", log)
    if case["state"] == "open":
        assert any(f"{REPO}#1:" in i["body"] for i in world.raised()), ("silent", case, log)
    else:
        assert issue["state"] == "CLOSED" and sent(), ("closed without an answer", case, log)
        assert not noticed or noticed[-1] in sent(), ("a lost answer was taken back in silence", log)


def _messages(world):
    return [(key, message) for key, messages in world.slack.thread_messages.items() for message in messages]


@pytest.mark.parametrize("part", range(4))
def test_people_and_failures_in_any_order(tmp_path, part):
    store_mod.Store(tmp_path / "state.db")._db.close()
    for seed in range(part, SEEDS, 4):
        folder = tmp_path / str(seed)
        folder.mkdir()
        shutil.copy(tmp_path / "state.db", folder)
        try:
            _any_order(World(folder), seed)
        except AssertionError as exc:
            raise AssertionError(f"seed {seed}: {exc}") from exc
        shutil.rmtree(folder)


def test_closed_case_followup_is_raised_until_explicitly_accounted_for(world):
    world.complain()
    world.close("hh-reply: Готово.")
    world.tick()
    world.complain(LATER, turn="T2")
    world.store.watch_mark_sent([(SITE, LATER)], kind="summary", now=time.time())
    world.tick()
    assert not world.raised()
    world.tick(cases.AFTER_ANSWER_S + cases.TAKEN_S)
    assert len(world.raised()) == 1
    assert sayd.message_link(SITE, LATER) in world.raised()[0]["body"]
    world.tick()
    assert len(world.raised()) == 1
    world.tick(cases.RAISE_EVERY_S)
    assert len(world.raised()) == 2
    assert [r["ts"] for r in world.rows()] == [LATER]
    assert len(world.slack.posts) == 3


def test_closed_case_without_a_followup_does_not_raise(world):
    world.complain()
    world.close("hh-reply: -")
    world.tick()
    world.tick(cases.TAKEN_S + 1)
    assert not world.raised()


@pytest.mark.parametrize("kind", ["valid", "edited", "hidden", "stranger", "wrong", "old", "open", "ambiguous"])
def test_followup_receipt_is_exact_and_requires_an_answered_case(world, kind):
    world.complain()
    world.complain(LATER, turn="T2")
    other = "1797000300.000003"
    world.complain(other, turn="T3")
    world.store.watch_mark_sent([(SITE, LATER), (SITE, other)], kind="summary", now=time.time())
    world.close("hh-reply: -")
    world.tick()
    before = len(world.slack.posts)
    stamp = ROOT if kind == "wrong" else LATER
    world.gh.say(world.issue, f"hh-covered: {stamp}", at=-60 if kind == "old" else 30,
                 login="nobody" if kind == "stranger" else "Vostos007")
    comment = world.issue["comments"][-1]
    comment["isMinimized"] = False
    if kind == "edited":
        comment["includesCreatedEdit"] = True
    if kind == "hidden":
        comment["isMinimized"] = True
    if kind == "open":
        world.gh.reopen(world.issue, at=10)
    if kind == "ambiguous":
        world.store.claim_site_owner_handoff((SITE, other, LATER))
    for _ in range(2):
        world.loop._look_again(world.store.case(SITE, ROOT), world.clock)
    assert {row["ts"] for row in world.rows()} == ({other} if kind == "valid" else {LATER, other})
    assert len(world.slack.posts) == before


@pytest.mark.parametrize("failure", ["ack", "digest", "lead"])
def test_followup_receipt_after_delivery_failure_and_watch_expiry(world, failure):
    world.complain()
    world.close("hh-reply: -")
    world.tick()
    before = len(world.slack.posts)

    def add(ts):
        world.store.watch_enqueue_item({"channel": SITE, "ts": ts, "who": "U1", "summary": "s",
                                        "permalink": "p", "route": "owner", "urgency": "later"},
                                       now=time.time(), claim=(SITE, ROOT, ts))

    if failure == "lead":
        add(ROOT + "-lead")
    add(LATER)
    if failure != "ack":
        world.store.record_site_owner_handoff((SITE, ROOT, LATER))
    if failure != "digest":
        world.store.watch_mark_sent([(SITE, LATER)], kind="summary", now=time.time())
    world.tick(cases.AFTER_ANSWER_S + cases.TAKEN_S)
    assert sayd.message_link(SITE, LATER) in world.raised()[0]["body"]
    world.gh.say(world.issue, f"hh-covered: {LATER}", at=60)
    world.issue["comments"][-1]["isMinimized"] = False
    world.issue["updatedAt"] = _iso(60)
    world.tick(cases.AFTER_ANSWER_EVERY_S + 1)
    assert {row["ts"] for row in world.rows()} == ({ROOT + "-lead"} if failure == "lead" else set())
    world.gh.calls.clear()
    world.tick(cases.RAISE_EVERY_S)
    assert not world.gh.calls
    assert len(world.raised()) == 1 and len(world.slack.posts) == before


def test_lead_ownership_allows_only_verified_followup_receipts(world, monkeypatch):
    world.complain()
    world.complain(LATER, turn="T2")
    world.close("hh-reply: -")
    world.tick()
    before = len(world.slack.posts)
    monkeypatch.setattr(cases, "lead_owns", lambda *_: True)
    world.tick(cases.AFTER_ANSWER_S + cases.TAKEN_S)
    assert len(world.raised()) == 1
    world.gh.say(world.issue, "hh-reply: Do not send while the lead owns this thread.", at=30)
    world.gh.say(world.issue, f"hh-covered: {LATER}", at=60)
    world.issue["comments"][-1]["isMinimized"] = False
    world.issue["updatedAt"] = _iso(60)
    world.tick(cases.AFTER_ANSWER_EVERY_S + 1)
    assert not world.rows()
    world.tick(cases.RAISE_EVERY_S)
    case = world.store.case(SITE, ROOT)
    assert case["state"] == "closed" and not case["sending"]
    assert len(world.raised()) == 1 and len(world.slack.posts) == before


def _employee_case(world, monkeypatch, *, user="U00000001", ts=ROOT):
    monkeypatch.setattr(world.loop, "_routes", {**INTAKE_ROUTES, **ROUTES})
    world.complain(ts, turn=ts)
    with world.store._db:
        world.store._db.execute("UPDATE admission_provenance SET user=? WHERE channel=? AND ts=?", (user, SITE, ts))


def test_case_mention_uses_only_admitted_employee_and_reconciles_unknown_send(world, monkeypatch):
    _employee_case(world, monkeypatch)
    assert world.slack.texts == [sayd.SITE_DIGEST_ACK]
    world.close("hh-reply: Проверили <@U00000009|Кто-то> <!here> <https://example.org|товар>.")
    world.slack.lose = True
    world.tick()
    assert world.store.case(SITE, ROOT)["state"] == "open"
    world.slack.lose = False
    world.tick()
    ack, text = world.slack.texts
    assert text.startswith("<@U00000001> Проверили ") and text.count("<@") == 1
    assert "<!here>" not in text and "<https://example.org|товар>" in text
    assert world.store.case(SITE, ROOT)["state"] == "closed"


@pytest.mark.parametrize("kind", ["owner", "self", "unknown", "bot", "app", "profile", "subtype", "missing", "later"])
def test_case_mention_skips_unproven_or_ambiguous_author(world, monkeypatch, kind):
    _employee_case(world, monkeypatch)
    if kind == "later":
        world.complain(LATER, turn="T2")
    elif kind == "self":
        monkeypatch.setattr(world.slack, "bot_user", "U00000001")
    else:
        changes = {"owner": ("user", INTAKE_ROUTES["roles"]["owner"]), "unknown": ("user", "bad"),
                   "bot": ("has_bot_id", 1), "app": ("has_app_id", 1), "profile": ("has_bot_profile", 1),
                   "subtype": ("subtype", "message_changed"), "missing": ("ts", LATER)}
        column, value = changes[kind]
        with world.store._db:
            world.store._db.execute(f"UPDATE admission_provenance SET {column}=? WHERE ts=?", (value, ROOT))
    world.close("hh-reply: Готово.")
    world.tick()
    assert world.slack.texts[-1] == "Готово." + ("\n\n" + cases.LATER_TEXT if kind == "later" else "")


def test_case_mention_explicit_same_thread_only(world, monkeypatch):
    _employee_case(world, monkeypatch)
    _employee_case(world, monkeypatch, user="U00000002", ts=LATER)
    world.close(f"hh-reply: [{LATER}] Готово.")
    world.tick()
    assert world.slack.texts[-1] == f"<@U00000002> Готово.\n\n{cases.LATER_TEXT}"
    assert world.store.case(SITE, ROOT)["state"] == "closed"


@pytest.mark.parametrize("selector", ["[oops]", "[1797000200.000002", "[1797000200.000002]", "foreign",
                                      "missing", "owner", "empty", "overlong"])
def test_case_mention_bad_selector_never_falls_back_to_first_author(world, monkeypatch, selector):
    _employee_case(world, monkeypatch)
    if selector in ("missing", "foreign", "owner"):
        thread = LATER if selector == "foreign" else ROOT
        world.store.claim_site_owner_handoff((SITE, thread, LATER))
        if selector != "missing":
            user = INTAKE_ROUTES["roles"]["owner"] if selector == "owner" else "U00000002"
            with world.store._db:
                world.store._db.execute(
                    "INSERT INTO admission_provenance VALUES (?, ?, ?, 'limited', NULL, 'safe', 0, 0, 0, ?, 1)",
                    (SITE, LATER, user, f"E{LATER}"))
        selector = f"[{LATER}]"
    body = {"empty": f"[{ROOT}]", "overlong": "Я" * sayd.CASE_REPLY_LIMIT}.get(selector, selector + " Готово.")
    world.close("hh-reply: " + body)
    world.tick()
    assert world.slack.texts == [sayd.SITE_DIGEST_ACK]
    assert world.store.case(SITE, ROOT)["state"] == "open" and world.raised()


def test_case_mention_does_not_change_silent_close(world, monkeypatch):
    _employee_case(world, monkeypatch)
    world.close("hh-reply: -")
    world.tick()
    assert world.slack.texts == [sayd.SITE_DIGEST_ACK]
    assert world.store.case(SITE, ROOT)["state"] == "closed"


def test_case_mention_accepts_exact_limit_and_defends_against_dms(world, monkeypatch):
    _employee_case(world, monkeypatch)
    prefix = "<@U00000001> "
    body = "Я" * (sayd.CASE_REPLY_LIMIT - len(prefix))
    world.close("hh-reply: " + body)
    world.tick()
    assert world.slack.texts[-1] == prefix + body
    for channel in ("D00000001", "C00000001"):
        assert not sayd.staff_reply_prefix(channel, "U00000001", INTAKE_ROUTES, "U00000002")
