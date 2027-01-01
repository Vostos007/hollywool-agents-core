"""The coordinator inbox (owner decision 17.12.2026): the bot never contacts
the owner.

Covers the sink itself (gh issue with the label + dedupe marker, the 0600
fallback file, the drain) and the cross-path guarantees: the shipped
prompts never tell the model to hand anything to the owner, and the
shipped config uses the coordinator sink.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import json
import re
import stat
from pathlib import Path

import pytest

from tools.hh import digest, inbox as inbox_mod, sayd
from tools.hh import store as store_mod

REPO = inbox_mod.DEFAULT_REPO


class FakeGh:
    """gh in-process: creates issues in `created`, lists them for markers."""

    def __init__(self, fail_times: int = 0):
        self.created: list[tuple[str, str, str]] = []  # (title, body, label)
        self.calls = 0
        self.fail_times = fail_times

    def run(self, argv):
        self.calls += 1
        if argv[0] == "api":
            items = [{"number": n, "body": body} for n, (_t, body, _l) in enumerate(self.created, 1)]
            return {"exit": 0, "timeout": False, "stdout": json.dumps(items).encode(), "stderr": b""}
        if argv[:2] == ["issue", "create"]:
            if self.calls <= self.fail_times:
                return {"exit": 1, "timeout": False, "stdout": b"", "stderr": b"boom"}
            title = argv[argv.index("--title") + 1]
            body = argv[argv.index("--body") + 1]
            label = argv[argv.index("--label") + 1]
            self.created.append((title, body, label))
            return {"exit": 0, "timeout": False,
                    "stdout": f"https://github.com/{REPO}/issues/{len(self.created)}".encode(), "stderr": b""}
        raise AssertionError(argv)


def audit_recorder():
    records = []

    class A:
        def record(self, kind, **fields):
            records.append((kind, fields))

    return A(), records


# --- the sink -----------------------------------------------------------------


def test_submit_creates_one_labeled_issue_with_the_marker_and_cleans_the_file(tmp_path):
    gh = FakeGh()
    audit, records = audit_recorder()
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh, audit=audit)
    assert box.submit("case:1", "H_H: итог дня", ["что сделано", "https://slack.com/archives/C1/p1"])
    assert len(gh.created) == 1
    title, body, label = gh.created[0]
    assert title == "H_H: итог дня"
    assert label == "hh:coordinator"
    assert "что сделано" in body and "hh-coordinator-key:" in body
    assert not box.path.exists() or box.path.read_text(encoding="utf-8") == ""  # delivered: file cleaned
    assert any(kind == "inbox-issue" for kind, _ in records)


def test_gh_failure_keeps_the_record_in_the_0600_fallback_file(tmp_path):
    gh = FakeGh(fail_times=10 ** 6)
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    assert box.submit("case:2", "H_H: сбой", ["бот упал"])
    assert gh.created == []
    text = box.path.read_text(encoding="utf-8")
    # ASCII-escaped JSON: only \n separates records (a U+2028 in a body is data)
    assert "\\u0431\\u043e\\u0442 \\u0443\\u043f\\u0430\\u043b" in text  # «бот упал» escaped
    assert inbox_mod.MARKER_PREFIX in text
    assert stat.S_IMODE(box.path.stat().st_mode) == 0o600
    assert box.pending() == 1


def test_no_gh_at_all_still_records_durably(tmp_path):
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=None)
    assert box.submit("case:3", "t", ["b"])
    assert box.pending() == 1
    assert box.drain() == 0  # nothing lost, nothing delivered yet


def test_drain_delivers_a_leftover_record_and_dedupes_by_marker(tmp_path):
    gh = FakeGh(fail_times=10 ** 6)
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    box.submit("case:4", "заголовок", ["тело"])
    assert gh.created == []
    gh.fail_times = 0  # gh recovers: the next drain (the listener runs one every
    box2 = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)  # idle pass) delivers
    assert box2.drain() == 1
    assert len(gh.created) == 1 and "тело" in gh.created[0][1]
    assert box2.pending() == 0
    # a rerun of the same escalation does not create a second issue
    box3 = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    box3.submit("case:4", "заголовок", ["тело"])
    assert len(gh.created) == 1  # found by the marker, not created twice


def test_submit_twice_same_key_makes_one_issue(tmp_path):
    gh = FakeGh()
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    box.submit("route:C1:1.0", "H_H: вопрос из Slack", ["суть"])
    box.submit("route:C1:1.0", "H_H: вопрос из Slack", ["суть"])
    assert len(gh.created) == 1


def test_submit_rejects_junk_keys_and_titles(tmp_path):
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=FakeGh())
    assert box.submit("", "t", ["b"]) is False
    assert box.submit("k", "  ", ["b"]) is False
    assert not box.path.exists()


def test_contacts_are_masked_and_permalink_survives(tmp_path):
    """hh-ticket PII rules at the choke point: phones, emails, mentions and
    other Slack markup never reach the issue body; a code-built permalink
    stays a working link."""
    gh = FakeGh()
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    box.submit("case:5", "заголовок",
               ["Клиент:",
                "Иван Петров, demo@example.test",
                "вопрос от <@U0STAFF001> про <https://evil.example|ссылку>",
                f"<https://slack.com/archives/{_HH_INTAKE}/p1730000000123456|сообщение>"])
    _title, body, _label = gh.created[0]
    assert "demo@example.test" not in body and "123-45-67" not in body
    assert "Иван Петров" not in body  # the label on the previous line covers the value line
    assert "<@U0STAFF001>" not in body
    assert f"https://slack.com/archives/{_HH_INTAKE}/p1730000000123456" in body  # permalink is a link
    assert "evil.example" not in body
    assert "(сообщение)" in body  # the code-built markup label survives masked


def test_contact_variants_across_line_breaks_and_spaces(tmp_path):
    gh = FakeGh()
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    box.submit("case:6b", "заголовок",
               ["Клиент:\r\nИван Петров, demo@example.test",
                "почта:\u00a0old@example.test",
                "Клиент:",
                f"https://slack.com/archives/{_HH_INTAKE}/p1730000000123456 (сообщение)"])
    _t, body, _l = gh.created[0]
    assert "Иван Петров" not in body and "demo@example.test" not in body
    assert "old@example.test" not in body
    assert f"https://slack.com/archives/{_HH_INTAKE}/p1730000000123456" in body  # never swallowed


def test_torn_tail_is_healed_not_swallowed(tmp_path):
    """A crash mid-append leaves a line without its trailing newline; the next
    append must not glue onto it, and the next rewrite must keep the fragment
    as its own line instead of eating the following record."""
    gh = FakeGh()
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    with open(box.path, "a", encoding="utf-8") as handle:
        handle.write('{"key": "hh-coordinator-key: torn", "ti')  # a crash mid-append
    box.submit("case:7", "вторая", ["тело-2"])
    assert len(gh.created) == 1  # the complete record survives the torn neighbour
    lines = box.path.read_text(encoding="utf-8").split("\n")
    assert any(line.startswith('{"key": "hh-coordinator-key: torn", "ti') for line in lines), \
        "the torn fragment is its own line (healed), not glued onto the next record"
    assert box.pending() == 0  # the valid record was delivered; only the fragment remains


def test_submit_is_serialized_by_the_flock(tmp_path):
    """The listener, the watchdog and the OnFailure unit share the file: a
    non-blocking submit NEVER interleaves with a foreign drain — it reports
    "not durable" (False) and keeps the file untouched, so the caller retries
    instead of racing the other drain's read-rewrite cycle."""
    import fcntl
    import os

    gh = FakeGh()
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    box.submit("case:8", "t", ["b"])
    assert len(gh.created) == 1
    lock_fd = os.open(box.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)  # a foreign drain holds the lock
        before = box.path.read_text(encoding="utf-8")
        assert box.submit("case:9", "t2", ["b2"], drain_now=False, blocking=False) is False
        assert box.path.read_text(encoding="utf-8") == before  # nothing appended
        assert len(gh.created) == 1
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
    assert box.submit("case:9", "t2", ["b2"], drain_now=False, blocking=False) is True
    assert box.pending() == 1  # durable now; the caller retries the delivery



def test_multiline_body_survives_the_caps_and_old_records_mask_at_send(tmp_path):
    """A digest arrives as one multiline text: real lines are kept whole, the
    tail is capped with an explicit note, and a record written by an OLD
    version of the module (raw contacts inside) is still masked at the gh
    send boundary."""
    gh = FakeGh()
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    digest_text = "\n".join(f"• пункт {n}: https://slack.com/archives/C1/p{n}" for n in range(9))
    box.submit("digest:1", "H_H: сводка очереди", [digest_text])
    assert len(gh.created) == 1
    body = gh.created[0][1]
    assert body.count("пункт") == 9 and body.count("slack.com/archives") == 9

    # an old-format record with raw contacts inside the file: the drain masks
    raw = json.dumps({"key": inbox_mod.MARKER_PREFIX + " legacy:1", "title": "H_H: старое",
                      "body": ["почта demo@example.test, тел +49 30 1234 5678, @ivanov"],
                      "queued_at": 1.0}, ensure_ascii=True)
    with open(box.path, "a", encoding="utf-8") as handle:
        handle.write(raw + "\n")
    assert box.drain() == 1
    legacy = gh.created[-1][1]
    assert "demo@example.test" not in legacy and "+49 30 1234 5678" not in legacy
    assert "@ivanov" not in legacy


def test_multibyte_torn_tail_does_not_blind_the_queue(tmp_path):
    """A crash mid-MULTIBYTE character makes the raw file undecodable; the
    queue must still see and deliver the valid records."""
    gh = FakeGh()
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    with open(box.path, "ab") as handle:
        handle.write(b"{\xd0")  # a crash mid-UTF-8-character
    box.submit("case:9", "нормальная", ["запись"])
    assert len(gh.created) == 1  # delivered despite the undecodable neighbour
    text = box.path.read_text(encoding="utf-8", errors="replace")
    assert any("{\ufffd" in line or line == "{\ufffd" for line in text.split("\n"))  # kept, own line


def test_each_crash_is_its_own_event(tmp_path):
    """Two crashes of the same unit are two distinct events: both reach gh
    (the marker dedupes only a retry of the SAME stored record — the record
    keys here come from the notifier's time_ns stamps)."""
    created = []

    class SeqGh:
        def __init__(self):
            self.n = 0

        def run(self, argv):
            if argv[0] == "api":
                return {"exit": 0, "timeout": False,
                        "stdout": json.dumps([{"number": n, "body": b} for n, b in enumerate(created, 1)]).encode(),
                        "stderr": b""}
            body = argv[argv.index("--body") + 1]
            created.append(body)
            return {"exit": 0, "timeout": False,
                    "stdout": f"https://github.com/x/y/issues/{len(created)}".encode(), "stderr": b""}

    gh = SeqGh()
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    import time as time_mod

    now = {"t": 1_700_000_000.0}
    live = inbox_mod.Inbox(state_dir=tmp_path, gh=gh, now=lambda: now["t"])
    live.submit("failure:hh-listener.service:1700000000", "H_H: сбой слушателя", ["упал 1"])
    now["t"] += 7200
    live.submit("failure:hh-listener.service:1700007200", "H_H: сбой слушателя", ["упал 2"])
    assert len(created) == 2


# --- the cross-path guarantees -------------------------------------------------


def test_shipped_prompts_never_send_anyone_to_the_owner():
    """The prompt grep gate: no staff-facing guidance may name the owner as a
    step («Илья/Илье/Ильи») or route anything to «владельц*». The owner's
    AUTHORITY (routes.toml [roles]) is untouched — this is about prompts."""
    prompts = Path(sayd.__file__).parent / "prompts"
    for path in sorted(prompts.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"Иль[яюеи]", text, re.IGNORECASE), path.name
        assert "владел" not in text.casefold(), path.name
        assert _HH_OWNER not in text, path.name


def test_shipped_sink_mode_is_the_coordinator_inbox():
    from tools.hh.routing import load_routes

    routes = load_routes(Path(sayd.__file__).parent / "routes.toml")
    cfg = digest.sink_settings(routes)
    assert cfg.mode == digest.COORDINATOR_MODE and cfg.on


def test_listener_digest_wiring_records_to_the_inbox_not_slack(tmp_path):
    """The listener's digest send, wired for coordinator_inbox, submits one
    record and never opens a DM (the FakePoster counts both)."""
    import tomllib

    from tests.test_hh_sayd import FakePoster
    from tools.hh import listener

    st = store_mod.Store(tmp_path / "state.db")
    audit, _records = audit_recorder()
    poster = FakePoster()
    box_records = []

    class Box:
        def submit(self, key, title, body):
            box_records.append((key, title, list(body)))
            return True

    routes_file = tmp_path / "routes.toml"
    routes_file.write_text(f'[roles]\nowner = "{_HH_OWNER}"\n[watch.sink]\nmode = "coordinator_inbox"\n')
    routes = tomllib.loads(routes_file.read_text())
    dg = listener._owner_digest(st, audit, poster, routes, inbox=Box())
    st.watch_enqueue_item({"channel": "C1", "ts": "1.0", "who": "", "summary": "суть",
                           "permalink": "", "route": "local", "urgency": "now"}, now=1.0)
    assert dg.tick() == 1
    assert len(box_records) == 1 and "суть" in box_records[0][2][0]
    assert poster.posts == [] and poster.dms == []  # no Slack at all in this mode


def test_digest_without_inbox_fails_loudly_and_writes_nothing(tmp_path, monkeypatch, caplog):
    """Without a wired inbox the coordinator digest fails LOUDLY (log + audit +
    False) — never a silent write to an unread fallback file (PR #976 follow-up:
    the Inbox(gh=None) dead end is gone)."""
    import logging

    import tomllib

    from tests.test_hh_sayd import FakePoster
    from tools.hh import listener

    st = store_mod.Store(tmp_path / "state.db")
    audit, records = audit_recorder()
    poster = FakePoster()
    routes_file = tmp_path / "routes.toml"
    routes_file.write_text(f'[roles]\nowner = "{_HH_OWNER}"\n[watch.sink]\nmode = "coordinator_inbox"\n')
    monkeypatch.setattr(listener, "ROUTES_FILE", routes_file)
    monkeypatch.setenv("HOME", str(tmp_path))  # ни записи в живой fallback-файл
    dg = listener._owner_digest(st, audit, poster, tomllib.loads(routes_file.read_text()))
    with caplog.at_level(logging.ERROR, logger="hh"):
        assert dg.send("Сводка очереди") is False
    assert any(kind == "watch-digest-failed" and fields.get("reason") == "inbox-unwired"
               for kind, fields in records)
    assert poster.posts == [] and poster.dms == []
    assert not (tmp_path / ".local" / "state" / "hh" / "coordinator-inbox.jsonl").exists()
    assert any("coordinator_inbox" in rec.message for rec in caplog.records)


def test_sayd_owner_question_kind_stays_refused_on_the_socket(tmp_path):
    """The in-process owner kinds (bus only now) are still refused over the
    socket: a model turn can never DM anyone."""
    from tests.test_hh_sayd import FakePoster

    st = store_mod.Store(tmp_path / "state.db")
    poster = FakePoster()
    request = {"turn_id": sayd.WATCH_DIGEST_KIND, "text": "x", "owner_dm": True}
    assert sayd.handle_request(st, poster, "O", lambda p: {}, request) == {"ok": False}
    assert poster.dms == []


@pytest.mark.parametrize("glue", ["\n", "\r", "\u2028", "\n  "])
def test_given_text_with_a_foreign_marker_when_submitted_then_the_other_record_is_still_delivered(tmp_path, glue):
    gh = FakeGh(fail_times=6)  # both records wait in the file first, like after a restart
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    assert box.submit("case:1", "H_H: вопрос", ["текст" + glue + box.marker("case:2")])
    assert box.submit("case:2", "H_H: вопрос", ["второй"])
    box.drain()
    box.drain()
    assert [body.splitlines()[-1] for _, body, _ in gh.created] == [box.marker("case:1"), box.marker("case:2")]
    assert box.pending() == 0


def test_given_same_wrapup_words_when_another_day_then_another_record(tmp_path, monkeypatch):
    gh = FakeGh()
    monkeypatch.setattr(sayd.inbox_mod, "Inbox", lambda gh=None, box=inbox_mod.Inbox(state_dir=tmp_path, gh=gh): box)
    for day in ("2026-12-30", "2026-12-30", "2026-12-31"):
        monkeypatch.setattr(sayd.time, "strftime", lambda _format, day=day: day)
        assert sayd._deliver_wrapup_inbox("Обращений не было.")
    assert len(gh.created) == 2  # a retry of one day is one record


def test_given_line_breaks_in_an_item_when_composed_then_one_line():
    line = digest.item_line({"channel": "C1", "summary": "один\rдва\u2028три\n\nчетыре"})
    assert line == "• <#C1> · один два три четыре"


def test_existing_issue_after_interrupted_create_is_audited(tmp_path):
    gh = FakeGh()
    audit, records = audit_recorder()
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh)
    box.submit("case:existing", "заголовок", ["тело"], drain_now=False)
    marker = box.marker("case:existing")
    gh.created.append(("заголовок", "тело\n" + marker, inbox_mod.LABEL))
    box2 = inbox_mod.Inbox(state_dir=tmp_path, gh=gh, audit=audit)
    assert box2.drain() == 1
    assert len(gh.created) == 1
    assert any(kind == "inbox-issue" and fields.get("issue") == 1 and fields.get("key") == marker
               for kind, fields in records)
    assert box2.pending() == 0


def test_audit_failure_does_not_fail_submit_or_drain(tmp_path):
    class BrokenAudit:
        def record(self, kind, **fields):
            raise OSError("audit file is not writable")

    gh = FakeGh(fail_times=10 ** 6)
    box = inbox_mod.Inbox(state_dir=tmp_path, gh=gh, audit=BrokenAudit())
    assert box.submit("case:broken-audit", "t", ["b"])
    gh.fail_times = 0
    box2 = inbox_mod.Inbox(state_dir=tmp_path, gh=gh, audit=BrokenAudit())
    assert box2.drain() == 1
    assert len(gh.created) == 1
    assert box2.pending() == 0
