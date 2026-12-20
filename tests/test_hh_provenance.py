"""Admission provenance + connector rejection (PR-1a, plan Part 1 step 3, A3/A6/S9).

- every VERIFIED admission writes one immutable attribution row in the same
  transaction as the message claim: human user id, computed role, subtype,
  presence flags of bot_id/app_id/bot_profile, the code-decided class and
  the event id;
- the row is never updated: a conflicting second insert refuses the whole
  admission and is logged; a restart reads the same row unchanged;
- the reader returns None for absent AND malformed rows (fail closed);
- connector/app events (bot_profile / app_id / bot_id) produce no triage,
  no reply, no enqueue and no provenance row — even with [relay].apps
  filled, which is itself a config error at load.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import logging

import pytest

from tests.test_hh_listener import BOT, OWNER, ROUTES, AuditSpy, FakePoster, make_listener
from tools.hh import store as store_mod
from tools.hh.routing import ROUTES_FILE, load_routes

INTAKE = _HH_INTAKE


def intake_event(**over):
    event = {
        "type": "message", "channel": INTAKE, "channel_type": "channel",
        "ts": "10.0", "user": "USTAFF1", "text": "баллы не начислили",
    }
    event.update(over)
    return event


# --- the immutable attribution row -------------------------------------------

def test_given_admitted_human_event_when_enqueued_then_provenance_row_has_exact_fields(tmp_path):
    # Given a staff complaint admitted in the intake channel, When the
    # admission transaction commits, Then the provenance row keyed by
    # (channel, event ts) carries exactly the contract fields.
    eng, st, poster, runner, _spy = make_listener(tmp_path)
    assert eng.handle_envelope("E1", intake_event()) == "queued"
    row = st.admission_provenance(INTAKE, "10.0")
    assert row is not None
    assert row["user"] == "USTAFF1"
    assert row["role"] == "limited"
    assert row["subtype"] is None
    assert row["cls"] == "money"  # code-decided, never model output
    assert (row["has_bot_id"], row["has_app_id"], row["has_bot_profile"]) == (0, 0, 0)
    assert row["event_id"] == "E1"
    assert isinstance(row["recorded_at"], float) and row["recorded_at"] > 0


def test_given_owner_and_subtype_events_when_admitted_then_role_and_subtype_recorded(tmp_path):
    # Boundary: an EXTENDED author and a human subtype land in the row too.
    eng, st, *_ = make_listener(tmp_path)
    assert eng.handle_envelope("E2", intake_event(user=OWNER, ts="11.0", text="разберись")) == "queued"
    assert eng.handle_envelope(
        "E3", intake_event(user="USTAFF2", ts="12.0", subtype="file_share", text="")
    ) == "queued"
    owner_row = st.admission_provenance(INTAKE, "11.0")
    # R2-4: «разберись» hits no positive safe entry → fail-closed `prod`
    assert (owner_row["role"], owner_row["cls"]) == ("extended", "prod")
    file_row = st.admission_provenance(INTAKE, "12.0")
    assert file_row["subtype"] == "file_share"
    assert file_row["cls"] == "prod"  # empty text fails closed, never `safe`


def test_given_restart_when_provenance_reread_then_row_unchanged(tmp_path):
    # A3: the row is written once; a restarted listener reads the same row.
    eng, st, *_ = make_listener(tmp_path)
    assert eng.handle_envelope("E1", intake_event()) == "queued"
    before = st.admission_provenance(INTAKE, "10.0")
    restarted = store_mod.Store(tmp_path / "state.db")
    assert restarted.admission_provenance(INTAKE, "10.0") == before


def test_given_conflicting_second_insert_when_enqueued_then_refused_and_logged(tmp_path, caplog):
    # The messages claim normally prevents a second admission of the same
    # (channel, ts); a provenance conflict therefore only appears when the
    # claim is gone but the immutable row is not. Given that state, When the
    # same message is admitted again with DIFFERENT attribution, Then the
    # whole admission is refused, the first row is unchanged and the
    # conflict is logged.
    eng, st, *_ = make_listener(tmp_path)
    assert eng.handle_envelope("E1", intake_event()) == "queued"
    first = st.admission_provenance(INTAKE, "10.0")
    # simulate a lost messages claim (the row is the surviving witness)
    with st._lock:
        st._db.execute("DELETE FROM messages WHERE channel = ? AND ts = ?", (INTAKE, "10.0"))
        st._db.commit()
    payload = {"event_id": "E1B", "channel": INTAKE, "thread_ts": "10.0", "user": "UATTACK",
               "ts": "10.0", "text": "x", "profile": "loyalty-intake", "authority": "report"}
    provenance = {"user": "UATTACK", "role": "extended", "subtype": None, "cls": "safe",
                  "has_bot_id": 0, "has_app_id": 0, "has_bot_profile": 0, "event_id": "E1B"}
    with caplog.at_level(logging.WARNING, logger="hh"):
        outcome = st.enqueue_and_finish_inbox(
            "E1B", INTAKE, "10.0", "loyalty-intake", payload, provenance=provenance)
    assert outcome == "provenance"
    assert st.admission_provenance(INTAKE, "10.0") == first  # unchanged
    assert "provenance conflict" in caplog.text


def test_provenance_conflict_does_not_starve_inbox(tmp_path):
    eng, st, poster, runner, spy = make_listener(tmp_path)
    eng._now = lambda: 1.0
    assert eng.handle_envelope("EDEMO0", intake_event()) == "queued"
    first = st.admission_provenance(INTAKE, "10.0")
    st.pop_batch("loyalty-intake")
    with st._lock:
        st._db.execute("DELETE FROM messages WHERE channel = ? AND ts = ?", (INTAKE, "10.0"))
        st._db.commit()
    poster.posts.clear()
    runner.calls.clear()

    conflicting = intake_event(user="UDEMO01")
    assert eng.receive("EDEMO1", conflicting) == "inboxed"
    assert eng.receive("EDEMO2", intake_event(ts="11.0")) == "inboxed"

    decisions = [eng.process_one(), eng.process_one()]
    assert decisions == [("EDEMO1", "refused"), ("EDEMO2", "queued")]
    assert eng.process_one() is None
    assert st.admission_provenance(INTAKE, "10.0") == first
    assert not st.message_claimed(INTAKE, "10.0")
    assert [row["event_id"] for row in st.pop_batch("loyalty-intake")] == ["EDEMO2"]
    assert runner.calls == ["loyalty-intake"]
    assert all(thread_ts == "11.0" for _, thread_ts, _, _ in poster.posts)
    assert ("refused", {"event_id": "EDEMO1", "reason": "provenance"}) in spy.records
    assert eng.handle_envelope("EDEMO1", conflicting) == "duplicate"


def test_given_absent_or_malformed_row_when_read_then_none(tmp_path):
    # Fail closed: a row that proves nothing satisfies no gate.
    eng, st, *_ = make_listener(tmp_path)
    assert eng.handle_envelope("E1", intake_event()) == "queued"
    assert st.admission_provenance(INTAKE, "999.0") is None  # absent
    # malformed rows: break each contract field in place
    with st._lock:
        st._db.execute(
            "INSERT INTO admission_provenance VALUES ('CJUNK','1.0','','limited',NULL,'money',0,0,0,'E',1.0)")
        st._db.execute(
            "INSERT INTO admission_provenance VALUES ('CJUNK','2.0','U1','hacker',NULL,'money',0,0,0,'E',1.0)")
        st._db.execute(
            "INSERT INTO admission_provenance VALUES ('CJUNK','3.0','U1','limited',NULL,'whatever',0,0,0,'E',1.0)")
        st._db.execute(
            "INSERT INTO admission_provenance VALUES ('CJUNK','4.0','U1','limited',NULL,'money',2,0,0,'E',1.0)")
        st._db.execute(
            "INSERT INTO admission_provenance VALUES ('CJUNK','5.0','U1','limited',NULL,'money',0,0,0,'',1.0)")
        st._db.commit()
    for ts in ("1.0", "2.0", "3.0", "4.0", "5.0"):
        assert st.admission_provenance("CJUNK", ts) is None, ts


def test_given_existing_state_db_when_migrated_then_additive_and_idempotent(tmp_path):
    # An old state.db (pre-provenance schema) gains the table on open, and
    # opening twice more changes nothing.
    db = tmp_path / "old.db"
    conn = store_mod.sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE messages (channel TEXT NOT NULL, ts TEXT NOT NULL, seen_at TEXT NOT NULL,"
        " PRIMARY KEY (channel, ts));"
        "CREATE TABLE queue (id INTEGER PRIMARY KEY AUTOINCREMENT, profile TEXT NOT NULL,"
        " payload TEXT NOT NULL, created TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);")
    conn.commit()
    conn.close()
    for _ in range(3):
        st = store_mod.Store(db)
        assert st.admission_provenance(INTAKE, "10.0") is None


def test_given_money_marker_beyond_message_limit_when_admitted_then_class_from_full_text(tmp_path):
    # R2-4 (Codex round 1, finding 4): admission classifies the FULL
    # original event text; the model-side clip (MESSAGE_LIMIT) must not
    # lose a money marker sitting past the cap — provenance stores only
    # the class, never the text.
    from tools.hh import classify, listener as listener_mod, reply
    long_text = "жалоба на работу " + "а" * listener_mod.MESSAGE_LIMIT + " верните деньги за подписку"
    assert len(long_text) > listener_mod.MESSAGE_LIMIT
    # sanity: the clipped copy the model would see really loses the marker
    assert classify.classify(reply.clip(long_text, listener_mod.MESSAGE_LIMIT)) == "prod"
    eng, st, *_ = make_listener(tmp_path)
    assert eng.handle_envelope("E-LONG", intake_event(text=long_text)) == "queued"
    assert st.admission_provenance(INTAKE, "10.0")["cls"] == "money"


# --- connector rejection before triage (A6/S9) -------------------------------

@pytest.mark.parametrize("marker", [
    {"bot_profile": {"name": "Connector"}},
    {"app_id": "ACONN1"},
    {"bot_id": "BCONN1"},
    {"bot_id": "BCONN1", "app_id": "ACONN1", "bot_profile": {"name": "x"}},
])
def test_given_connector_event_in_intake_channel_when_handled_then_nothing_happens(
        tmp_path, marker):
    # Given a connector/app post in the intake channel, When handled, Then
    # there is no triage (no queue row), no reply and no provenance row —
    # the event is ignored BEFORE all of it.
    eng, st, poster, runner, spy = make_listener(tmp_path)
    assert eng.handle_envelope("E-CONN", intake_event(**marker)) == "ignored"
    assert st.pop_batch("loyalty-intake") == []
    assert st.queue_length("loyalty-intake") == 0
    assert poster.posts == [] and poster.reactions == []
    assert runner.calls == []
    assert st.admission_provenance(INTAKE, "10.0") is None
    assert any(kind == "ignored" for kind, _ in spy.records)


def test_given_connector_event_with_relay_allowlist_filled_when_handled_then_still_ignored(tmp_path):
    # The allowlist is dead at admission: even a routes dict that still
    # names the connector (bypassing the load-time config error) changes
    # nothing — the strongest form of "regardless of [relay].apps".
    routes = {**ROUTES, "relay": {"apps": ["BCONN1", "ACONN1"]}}
    eng, st, poster, runner, _spy = make_listener(tmp_path, routes=routes)
    for i, marker in enumerate(({"bot_id": "BCONN1"}, {"app_id": "ACONN1"},
                                {"bot_profile": {"name": "Connector"}})):
        assert eng.handle_envelope(f"E-R{i}", intake_event(ts=f"2{i}.0", **marker)) == "ignored"
    assert st.pop_batch("loyalty-intake") == []
    assert poster.posts == [] and poster.reactions == [] and runner.calls == []
    for i in range(3):
        assert st.admission_provenance(INTAKE, f"2{i}.0") is None


def test_given_nonempty_relay_apps_when_routes_loaded_then_config_error(tmp_path):
    # Fail closed with a clear message at load: the config must not promise
    # a behavior the code no longer has.
    bad = tmp_path / "routes.toml"
    bad.write_text(
        f'[channels]\n{_HH_INTAKE} = "loyalty-intake"\n[relay]\napps = ["BCONN1"]\n',
        encoding="utf-8")
    with pytest.raises(ValueError, match="relay"):
        load_routes(bad)
    # and the empty list stays loadable (the shipped shape)
    good = tmp_path / "good.toml"
    good.write_text(f'[channels]\n{_HH_INTAKE} = "loyalty-intake"\n[relay]\napps = []\n',
                    encoding="utf-8")
    assert load_routes(good)["relay"]["apps"] == []
    assert load_routes(ROUTES_FILE)["relay"]["apps"] == []
