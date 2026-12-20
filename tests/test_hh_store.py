"""Persistent store: event dedupe, answer cache, per-day sessions, turn queue.

Everything lives in one sqlite file under ~/.local/state/hh/ so that a
redelivered event or a restart never changes the outcome.
"""
import hashlib
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from tools.hh import store


def make(tmp_path):
    return store.Store(tmp_path / "hh" / "state.db")


@pytest.mark.parametrize("method", ["day_status", "end_turn"])
def test_session_operations_require_keyword_authority(tmp_path, method):
    operation = getattr(make(tmp_path), method)
    with pytest.raises(TypeError):
        operation("general", "2026-11-02")
    with pytest.raises(TypeError):
        operation("general", "2026-11-02", "report")


def test_existing_state_dir_is_private_under_umask_022(tmp_path):
    import os
    import stat

    directory = tmp_path / 'state'
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    old = os.umask(0o022)
    try:
        store.Store(directory / 'state.db')
    finally:
        os.umask(old)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_redelivered_event_is_claimed_once(tmp_path):
    # Given an event seen for the first time
    st = make(tmp_path)
    assert st.claim_event("E1") is True
    # When the same event_id is redelivered (retry_attempt=1)
    # Then the claim fails: no duplicate reply
    assert st.claim_event("E1") is False


def test_dedupe_survives_a_restart(tmp_path):
    # Given a listener claimed an event and restarted
    st = make(tmp_path)
    st.claim_event("E1")
    reopened = make(tmp_path)
    # When the platform redelivers the same event_id
    # Then it is still recognised as seen
    assert reopened.claim_event("E1") is False


def test_same_message_under_two_event_ids_is_claimed_once(tmp_path):
    # Given Slack delivered one mentioned message as app_mention and as a
    # plain message (different event ids, same channel and ts)
    st = make(tmp_path)
    # Then the channel+ts claim holds exactly once.
    # Bug caught: two acks and two model turns for one message.
    assert st.claim_message("C1", "10.0") is True
    assert st.claim_message("C1", "10.0") is False
    assert st.claim_message("C1", "11.0") is True  # another message: fine
    assert st.claim_message("C2", "10.0") is True  # another channel: fine


def test_message_claim_survives_a_restart(tmp_path):
    st = make(tmp_path)
    st.claim_message("C1", "10.0")
    reopened = make(tmp_path)
    assert reopened.claim_message("C1", "10.0") is False


def test_inbox_put_files_each_message_once(tmp_path):
    # r7-A: the pre-ack transaction. The event_key PRIMARY KEY and the
    # (channel, ts) unique index each make a copy a no-op.
    st = make(tmp_path)
    event = {"channel": "C1", "ts": "10.0", "user": "U1", "text": "привет"}
    assert st.inbox_put("E1", event, now=1.0) is True
    assert st.inbox_put("E1", event, now=2.0) is False  # the same envelope again
    assert st.inbox_put("catchup:C1:10.0", event, now=3.0) is False  # another copy of the message
    assert st.inbox_count() == 1
    key, payload, attempts = st.inbox_next()
    assert key == "E1" and payload == event and attempts == 0


def test_inbox_next_takes_the_oldest_row_first(tmp_path):
    st = make(tmp_path)
    st.inbox_put("E2", {"channel": "C1", "ts": "11.0"}, now=2.0)
    st.inbox_put("E1", {"channel": "C1", "ts": "10.0"}, now=1.0)
    # Arrival order, and taking does not remove: only an outcome transaction does.
    assert st.inbox_next()[0] == "E1"
    assert st.inbox_next()[0] == "E1"
    st.finish_inbox("E1")
    assert st.inbox_next()[0] == "E2"
    assert st.inbox_count() == 1


def test_inbox_put_survives_a_restart(tmp_path):
    st = make(tmp_path)
    st.inbox_put("E1", {"channel": "C1", "ts": "10.0"}, now=1.0)
    reopened = make(tmp_path)
    assert reopened.inbox_count() == 1
    assert reopened.inbox_put("E1", {"channel": "C1", "ts": "10.0"}, now=2.0) is False


def test_inbox_dedup_key_includes_the_event_kind(tmp_path):
    # r8: the plain `message` copy and the `app_mention` copy of ONE Slack
    # message share (channel, ts). The inbox key includes the event kind, so
    # the two copies are two rows (whichever reaches the model first wins the
    # admission-level channel+ts claim) while a second copy of the SAME kind
    # still files exactly once.
    st = make(tmp_path)
    plain = {"type": "message", "channel": "C1", "ts": "10.0"}
    mention = {"type": "app_mention", "channel": "C1", "ts": "10.0"}
    assert st.inbox_put("E-P", plain, now=1.0, kind="plain") is True
    assert st.inbox_put("E-M", mention, now=2.0, kind="mention") is True
    assert st.inbox_put("E-M2", mention, now=3.0, kind="mention") is False
    assert st.inbox_put("E-P2", plain, now=4.0, kind="plain") is False
    assert st.inbox_count() == 2


def test_inbox_kind_migration_rebuilds_the_unique_index(tmp_path):
    # Given a state.db from before r8: no `kind` column, the unique index
    # covers (channel, ts) only, and a plain row is pending in the inbox.
    db_path = tmp_path / "state.db"
    db = sqlite3.connect(db_path)
    db.executescript(
        "CREATE TABLE inbox ("
        " event_key TEXT PRIMARY KEY, channel TEXT NOT NULL, ts TEXT NOT NULL,"
        " thread_ts TEXT, user TEXT, payload_json TEXT NOT NULL,"
        " received_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);"
        "CREATE UNIQUE INDEX inbox_channel_ts ON inbox (channel, ts);"
    )
    db.executemany(
        "INSERT INTO inbox (event_key, channel, ts, payload_json, received_at) VALUES (?, ?, ?, ?, ?)",
        [("E-P", "C1", "10.0", '{"type": "message", "channel": "C1", "ts": "10.0"}', 1.0),
         ("E-M", "C1", "11.0", '{"type": "app_mention", "channel": "C1", "ts": "11.0"}', 2.0)],
    )
    db.commit()
    db.close()
    # When the store opens, Then the column exists, the pending rows are
    # classified by their stored payload and the index covers (channel, ts,
    # kind) — idempotently, without losing a row.
    st = store.Store(db_path)
    kinds = dict(st._db.execute("SELECT event_key, kind FROM inbox"))
    assert kinds == {"E-P": "plain", "E-M": "mention"}
    indexed = [row[2] for row in st._db.execute("PRAGMA index_info(inbox_channel_ts)")]
    assert indexed == ["channel", "ts", "kind"]
    assert st.inbox_put("E-M2", {"type": "app_mention", "channel": "C1", "ts": "10.0"},
                        now=3.0, kind="mention") is True
    reopened = store.Store(db_path)
    assert [row[2] for row in reopened._db.execute("PRAGMA index_info(inbox_channel_ts)")] == \
        ["channel", "ts", "kind"]
    assert reopened.inbox_count() == 3


def test_inbox_put_fails_fast_on_a_locked_database(tmp_path):
    # r8: the inbox INSERT is the whole pre-ack work of a Socket Mode
    # envelope (3 s budget): a locked db must not hold it for the 5 s
    # connect default. The statement runs with a busy timeout of at most
    # 1 s and the error propagates — the envelope is not acked, Slack
    # redelivers and the catch-up pass covers the channels.
    st = make(tmp_path)
    assert st.inbox_put("E-WARM", {"channel": "C1", "ts": "1.0"}, now=1.0) is True
    other = sqlite3.connect(tmp_path / "hh" / "state.db")
    other.execute("BEGIN IMMEDIATE")
    other.execute("INSERT INTO events (event_id, seen_at) VALUES ('HOLD', 'x')")
    started = time.monotonic()
    try:
        with pytest.raises(sqlite3.OperationalError):
            st.inbox_put("E-LOCKED", {"channel": "C1", "ts": "2.0"}, now=2.0)
        held = time.monotonic() - started
        assert held < 2.5  # ~1 s busy timeout, far under the old 5 s wait
    finally:
        other.rollback()
        other.close()
    # With the lock gone the same insert files normally.
    assert st.inbox_put("E-LOCKED", {"channel": "C1", "ts": "2.0"}, now=3.0) is True


def test_enqueue_and_finish_inbox_claims_queues_and_clears_in_one_step(tmp_path):
    # r7-A: the event claim, the channel+ts claim, the queue row and the
    # inbox delete land in ONE transaction; a claim that already existed
    # answers by name, the inbox row goes either way, nothing double-writes.
    st = make(tmp_path)
    st.inbox_put("E1", {"channel": "C1", "ts": "10.0"}, now=1.0)
    payload = {"event_id": "E1", "ack_ts": None}
    assert st.enqueue_and_finish_inbox("E1", "C1", "10.0", "general", payload) is None
    assert st.queue_length("general") == 1 and st.inbox_count() == 0
    # the same message under a second event id: the channel+ts claim answers
    st.inbox_put("E2", {"channel": "C1", "ts": "10.0"}, now=2.0)
    assert st.enqueue_and_finish_inbox("E2", "C1", "10.0", "general", {"event_id": "E2"}) == "message"
    # the same event key again: the event claim answers
    st.inbox_put("E1", {"channel": "C1", "ts": "11.0"}, now=3.0)
    assert st.enqueue_and_finish_inbox("E1", "C1", "11.0", "general", payload) == "event"
    assert st.queue_length("general") == 1  # no second row either way
    assert st.inbox_count() == 0  # decided copies leave nothing pending
    assert st.message_claimed("C1", "10.0") and not st.message_claimed("C1", "11.0")


def test_enqueue_and_finish_inbox_rolls_back_completely_on_failure(tmp_path):
    st = make(tmp_path)
    st.inbox_put("E1", {"channel": "C1", "ts": "10.0"}, now=1.0)
    real_dumps = store.json.dumps

    def broken_mid_transaction(*args, **kwargs):
        store.json.dumps = real_dumps
        raise OSError("state disk is gone")

    store.json.dumps = broken_mid_transaction
    try:
        with pytest.raises(OSError):
            st.enqueue_and_finish_inbox("E1", "C1", "10.0", "general", {"event_id": "E1"})
    finally:
        store.json.dumps = real_dumps
    assert st.queue_length("general") == 0
    assert st.message_claimed("C1", "10.0") is False
    assert st.inbox_count() == 1  # the row stays pending for the restart


def test_set_ack_ts_patches_the_queued_row(tmp_path):
    # The queue row is written before the ack is posted; the text ack's ts
    # is attached afterwards so the answer can replace the ack in place.
    st = make(tmp_path)
    st.inbox_put("E1", {"channel": "C1", "ts": "10.0"}, now=1.0)
    st.enqueue_and_finish_inbox("E1", "C1", "10.0", "general", {"event_id": "E1", "ack_ts": None})
    st.set_ack_ts("E1", "7.7")
    assert st.pop_batch("general")[0]["ack_ts"] == "7.7"


def test_claim_and_finish_inbox_for_a_service_reply(tmp_path):
    # The service path queues nothing: both claims and the inbox delete in
    # one transaction, so a redelivery or the plain copy of the same message
    # never re-answers.
    st = make(tmp_path)
    st.inbox_put("E1", {"channel": "C1", "ts": "10.0"}, now=1.0)
    assert st.claim_and_finish_inbox("E1", "C1", "10.0") is None
    assert st.inbox_count() == 0
    st.inbox_put("E1", {"channel": "C1", "ts": "11.0"}, now=2.0)
    assert st.claim_and_finish_inbox("E1", "C1", "11.0") == "event"
    st.inbox_put("E2", {"channel": "C1", "ts": "10.0"}, now=3.0)
    assert st.claim_and_finish_inbox("E2", "C1", "10.0") == "message"
    assert st.inbox_count() == 0
    assert st.queue_length("general") == 0


def test_finish_inbox_leaves_no_claims_behind(tmp_path):
    # A decided-but-not-queued outcome (ignored / not-model) writes nothing:
    # a later copy that reaches the model can still queue the message.
    st = make(tmp_path)
    st.inbox_put("E1", {"channel": "C1", "ts": "10.0"}, now=1.0)
    st.finish_inbox("E1")
    assert st.inbox_count() == 0
    assert st.message_claimed("C1", "10.0") is False


def test_inbox_fail_moves_the_row_to_failed_requests_after_three_attempts(tmp_path):
    # r7-A: a processing exception leaves the row with attempts+1; the third
    # failure records it in failed_requests (no text) and empties the inbox
    # in the SAME transaction.
    st = make(tmp_path)
    st.inbox_put("E1", {"channel": "C1", "ts": "10.0"}, now=1.0)
    assert st.inbox_fail("E1", "general", now="2026-11-21") is False
    assert st.inbox_fail("E1", "general", now="2026-11-21") is False
    assert st.inbox_next()[2] == 2
    assert st.inbox_fail("E1", "general", now="2026-11-21") is True
    assert st.inbox_count() == 0
    assert st.failed_request_count("general") == 1
    row = st._db.execute("SELECT event_id, reason FROM failed_requests").fetchone()
    assert row == ("E1", "inbox-processing")


def test_known_thread_is_recorded_once_and_survives_a_restart(tmp_path):
    st = make(tmp_path)
    assert st.known_thread("C1", "10.0") is False
    st.remember_thread("C1", "10.0")
    st.remember_thread("C1", "10.0")  # idempotent
    assert st.known_thread("C1", "10.0") is True
    assert st.known_thread("C1", "11.0") is False
    reopened = make(tmp_path)
    assert reopened.known_thread("C1", "10.0") is True


def test_remember_thread_sets_the_cursor_to_the_trigger(tmp_path):
    # r7-B: the reply cursor is the ts of the message that made the bot
    # join the thread — the trigger, not the thread root. Without a trigger
    # the registration moment is the cursor, and a later remember_thread
    # never moves an existing cursor (that would skip unread replies).
    st = make(tmp_path)
    st.remember_thread("C1", "10.0", "general", now=2000.0, trigger_ts="10.0")
    assert st.thread_reply_cursor("C1", "10.0") == "10.0"
    # A later call with a newer trigger keeps the first cursor.
    st.remember_thread("C1", "10.0", "general", now=2010.0, trigger_ts="2010.000000")
    assert st.thread_reply_cursor("C1", "10.0") == "10.0"
    # No trigger: the registration moment is the cursor.
    st.remember_thread("C1", "20.0", now=2000.5)
    assert st.thread_reply_cursor("C1", "20.0") == "2000.500000"
    # Junk never becomes a cursor.
    st.remember_thread("C1", "30.0", now=2000.5, trigger_ts="nonsense")
    assert st.thread_reply_cursor("C1", "30.0") == "2000.500000"
    # The cursor advances only through the catch-up walk, in one write.
    st.advance_reply_cursor("C1", "10.0", "11.500000")
    assert st.thread_reply_cursor("C1", "10.0") == "11.500000"


def test_legacy_threads_get_a_reply_cursor_at_the_migration_moment(tmp_path):
    # r7-B: rows recorded before reply_cursor existed start scanning from
    # the migration moment: replies older than it were covered (or knowingly
    # skipped) by the old window scan and never become requests.
    import sqlite3

    path = tmp_path / "old-cursor.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE threads (channel TEXT NOT NULL, thread_ts TEXT NOT NULL, "
               "profile TEXT, served_at REAL, PRIMARY KEY (channel, thread_ts))")
    db.execute("INSERT INTO threads VALUES ('C1', '10.0', 'general', 1000.0)")
    db.commit()
    db.close()
    migrated_at = 1_771_000_000.0
    st = store.Store(path, now=migrated_at)
    assert st.thread_reply_cursor("C1", "10.0") == "1771000000.000000"


def test_cache_hit_within_ten_minutes_only(tmp_path):
    st = make(tmp_path)
    st.cache_put("U1", "C0", "T0", "когда зарплата?", "ответ", now=1000.0)
    # Same user, same question, 9 minutes later: hit.
    assert st.cache_get("U1", "C0", "T0", "когда зарплата?", now=1000.0 + 540, ttl=600) == "ответ"
    # Eleven minutes later: expired, the model must run again.
    assert st.cache_get("U1", "C0", "T0", "когда зарплата?", now=1000.0 + 660, ttl=600) is None


def test_cache_normalizes_question_whitespace_and_case(tmp_path):
    st = make(tmp_path)
    st.cache_put("U1", "C0", "T0", "Когда   ЗАРПЛАТА?", "ответ", now=1000.0)
    # The question normalizes; the user id stays exact (Slack ids are case-sensitive).
    assert st.cache_get("U1", "C0", "T0", "когда зарплата?", now=1001.0, ttl=600) == "ответ"
    assert st.cache_get("u1", "C0", "T0", "когда зарплата?", now=1001.0, ttl=600) is None


def test_cache_is_per_user(tmp_path):
    st = make(tmp_path)
    st.cache_put("U1", "C0", "T0", "вопрос", "ответ", now=1000.0)
    assert st.cache_get("U2", "C0", "T0", "вопрос", now=1001.0, ttl=600) is None


def test_queue_batches_per_profile_in_order(tmp_path):
    st = make(tmp_path)
    st.enqueue("general", {"event_id": "E1"})
    st.enqueue("loyalty-intake", {"event_id": "E2"})
    st.enqueue("general", {"event_id": "E3"})
    batch = st.pop_batch("general")
    # Only this profile's events, in arrival order, removed from the queue.
    assert [item["event_id"] for item in batch] == ["E1", "E3"]
    assert st.pop_batch("general") == []
    assert [item["event_id"] for item in st.pop_batch("loyalty-intake")] == ["E2"]


def test_queue_length_counts_pending(tmp_path):
    st = make(tmp_path)
    st.enqueue("general", {"event_id": "E1"})
    st.enqueue("general", {"event_id": "E2"})
    assert st.queue_length("general") == 2


def test_session_counts_turns_per_profile_and_day(tmp_path):
    st = make(tmp_path)
    # First turn of the day: fresh session.
    assert st.begin_turn("general", "2026-11-02") == (0, "fresh")
    st.end_turn("general", "2026-11-02", authority="report")
    # Next turn the same day resumes the same session.
    assert st.begin_turn("general", "2026-11-02") == (1, "resumed")
    # Another profile is independent.
    assert st.begin_turn("loyalty-intake", "2026-11-02") == (0, "fresh")


def test_legacy_sessions_migrate_without_resuming_under_new_authorities(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE sessions (profile TEXT, day TEXT, opened_at TEXT, closed_at TEXT, turns INTEGER, PRIMARY KEY(profile, day))")
    db.execute("INSERT INTO sessions VALUES ('general', '2026-11-02', 'old', NULL, 2)")
    db.commit()
    db.close()
    st = store.Store(path)
    assert st.day_status("general", "2026-11-02", authority="legacy") == ("open", 2)
    assert st.begin_turn("general", "2026-11-02", "task") == (0, "fresh")
    assert st.begin_turn("general", "2026-11-02", "report") == (0, "fresh")
    st.end_turn("general", "2026-11-02", authority="report")
    assert store.Store(path).day_status("general", "2026-11-02", authority="legacy") == ("open", 2)


def test_authorities_have_independent_session_state(tmp_path):
    st = make(tmp_path)
    st.begin_turn("general", "2026-11-02", "report")
    st.end_turn("general", "2026-11-02", authority="report")
    assert st.begin_turn("general", "2026-11-02", "task") == (0, "fresh")
    st.end_turn("general", "2026-11-02", authority="task")
    st.close_day("general", "2026-11-02", "report")
    assert st.day_status("general", "2026-11-02", authority="task") == ("open", 1)


def test_close_day_and_status(tmp_path):
    st = make(tmp_path)
    assert st.day_status("general", "2026-11-02", authority="report") == ("none", 0)
    st.begin_turn("general", "2026-11-02")
    st.end_turn("general", "2026-11-02", authority="report")
    assert st.day_status("general", "2026-11-02", authority="report") == ("open", 1)
    st.close_day("general", "2026-11-02")
    assert st.day_status("general", "2026-11-02", authority="report") == ("closed", 1)


def test_store_survives_access_from_a_second_thread(tmp_path):
    # Finding B8: Socket Mode handlers run on their own threads while the turn
    # runner uses the same store; the connection must take that.
    import threading

    st = make(tmp_path)
    errors = []

    def hammer():
        try:
            for i in range(50):
                st.claim_event(f"E{i}")
                st.enqueue("general", {"event_id": f"E{i}"})
                st.cache_put("U1", "C0", "T0", f"вопрос {i}", "ответ", now=1000.0 + i)
                st.begin_turn("general", "2026-11-02")
                st.day_status("general", "2026-11-02", authority="report")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=hammer) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert st.queue_length("general") == 200  # 4 threads × 50, none lost, none crashed


def test_begin_turn_reports_a_closed_day_instead_of_resuming_it(tmp_path):
    # Finding C13: after the wrap-up the session is closed; begin_turn must
    # say so, not hand out a resume of a closed session.
    st = make(tmp_path)
    st.begin_turn("general", "2026-11-02")
    st.end_turn("general", "2026-11-02", authority="report")
    st.close_day("general", "2026-11-02")
    assert st.begin_turn("general", "2026-11-02") == (1, "closed")


def test_next_day_is_the_calendar_successor():
    assert store.next_day("2026-11-02") == "2026-11-03"
    assert store.next_day("2026-11-30") == "2026-12-01"


def test_close_stale_days_closes_only_earlier_open_sessions(tmp_path):
    st = make(tmp_path)
    st.begin_turn("general", "2026-11-01")
    st.end_turn("general", "2026-11-01", authority="report")
    st.begin_turn("general", "2026-11-02")
    st.end_turn("general", "2026-11-02", authority="report")
    st.close_day("general", "2026-11-02")
    closed = st.close_stale_days("2026-11-02")
    # The earlier open day is closed; today's already-closed day is untouched.
    assert closed == [("general", "report", "2026-11-01")]
    assert st.day_status("general", "2026-11-01", authority="report") == ("closed", 1)
    assert st.close_stale_days("2026-11-02") == []


def test_legacy_threads_get_a_served_at_so_catchup_still_recovers_them(tmp_path):
    # P2: rows recorded before served_at existed stayed NULL for ever, so a
    # reply missed yesterday in a thread the bot served was never recovered.
    import sqlite3
    import time

    path = tmp_path / "old-threads.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE threads (channel TEXT NOT NULL, thread_ts TEXT NOT NULL, PRIMARY KEY (channel, thread_ts))")
    db.execute("CREATE TABLE messages (channel TEXT NOT NULL, ts TEXT NOT NULL, seen_at TEXT NOT NULL, PRIMARY KEY (channel, ts))")
    db.execute("INSERT INTO threads VALUES ('C1', '10.0')")
    db.execute("INSERT INTO threads VALUES ('C1', '20.0')")
    # An old root with a recent bot reply: the root's date says nothing about
    # whether the thread is worth checking, so it is not used (r4).
    db.execute("INSERT INTO messages VALUES ('C1', '10.0', '2020-01-01')")
    db.commit()
    db.close()
    st = store.Store(path)
    served = st.recent_served_threads(time.time() - 7 * 86400)
    # Every pre-migration thread counts as served at the migration moment and
    # is therefore checked for a full 7 days, then ages out.
    assert ("C1", "10.0") in served
    assert ("C1", "20.0") in served


def test_legacy_threads_age_out_seven_days_after_the_migration(tmp_path):
    # r4 finding 6: the backfill uses the migration moment (injected clock),
    # not the root message date, so an old thread with a recent reply is not
    # dropped out of the window before it was ever checked.
    import sqlite3

    path = tmp_path / "old-threads.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE threads (channel TEXT NOT NULL, thread_ts TEXT NOT NULL, PRIMARY KEY (channel, thread_ts))")
    db.execute("CREATE TABLE messages (channel TEXT NOT NULL, ts TEXT NOT NULL, seen_at TEXT NOT NULL, PRIMARY KEY (channel, ts))")
    db.execute("INSERT INTO threads VALUES ('C1', '10.0')")
    db.execute("INSERT INTO messages VALUES ('C1', '10.0', '2020-01-01')")
    db.commit()
    db.close()
    migrated_at = 1_771_000_000.0
    st = store.Store(path, now=migrated_at)
    assert st.recent_served_threads(migrated_at - 7 * 86400) == [("C1", "10.0")]
    # One window later the row ages out through the normal rule.
    assert st.recent_served_threads(migrated_at + 8 * 86400) == []


def test_legacy_thread_without_any_timestamp_counts_as_served_now(tmp_path):
    # No evidence at all: the row must still be recoverable once, so it
    # counts as served now and ages out through the normal window.
    import sqlite3
    import time

    path = tmp_path / "bare-threads.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE threads (channel TEXT NOT NULL, thread_ts TEXT NOT NULL, PRIMARY KEY (channel, thread_ts))")
    db.execute("INSERT INTO threads VALUES ('C1', '30.0')")
    db.commit()
    db.close()
    st = store.Store(path)
    assert ("C1", "30.0") in st.recent_served_threads(time.time() - 7 * 86400)


def test_legacy_turns_migrate_without_granting_authority(tmp_path):
    import sqlite3
    from tools.hh import sayd

    path = tmp_path / 'old-turns.db'
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE turn_targets (turn_id TEXT PRIMARY KEY, profile TEXT NOT NULL, targets TEXT NOT NULL, opened_at TEXT NOT NULL, posts INTEGER NOT NULL DEFAULT 0, closed_at TEXT)')
    db.execute('INSERT INTO turn_targets VALUES (?, ?, ?, ?, 0, NULL)', ('old', 'general', '[["C1", "1.0"]]', ''))
    db.commit()
    db.close()
    st = store.Store(path)
    assert st.turn_info('old')['authority'] == 'unknown'
    assert sayd.resolve(st, 'old', 1, False) is None
    assert sayd.resolve(st, 'old', None, True) is None
    assert store.Store(path).turn_info('old')['authority'] == 'unknown'


def test_turn_registry_open_count_close(tmp_path):
    st = make(tmp_path)
    st.open_turn("T1", "general", [["C1", "1.0"]], authority="task")
    info = st.turn_info("T1")
    assert info == {"profile": "general", "targets": [["C1", "1.0"]], "closed": False, "posts": 0,
                    "authority": "task", "summary_delivered": False, "reads": False, "ops_notice": False, "ops_owner_notice": False,
                    "trigger_ts": None, "say_attempts": 0, "say_text": None, "say_text_count": 0}
    assert st.count_turn_post("T1") is True
    assert st.turn_info("T1")["posts"] == 1
    st.close_turn("T1")
    assert st.turn_info("T1")["closed"] is True
    # A closed turn takes no new posts and an unknown one never does.
    assert st.count_turn_post("T1") is False
    assert st.count_turn_post("Tunknown") is False
    assert st.turn_info("Tunknown") is None


def test_turn_registry_counts_attempts_and_delivered_text(tmp_path):
    # r6 #832: hh-say attempts are counted even when Slack rejects the post
    # (a failed delivery is never chosen silence), and the FIRST delivered
    # text is remembered while a second delivered post makes the turn's
    # answer ambiguous — say_text stays the first, the count grows past 1.
    st = make(tmp_path)
    st.open_turn("T1", "general", [["C1", "1.0"]], authority="task")
    assert st.count_turn_attempt("T1") is True
    assert st.turn_info("T1")["say_attempts"] == 1 and st.turn_info("T1")["posts"] == 0
    st.record_say_text("T1", "заказ отправлен вчера")
    st.record_say_text("T1", "уточнение")
    info = st.turn_info("T1")
    assert info["say_text"] == "заказ отправлен вчера" and info["say_text_count"] == 2
    st.close_turn("T1")
    # A closed turn counts neither attempts nor texts; unknown ids neither.
    assert st.count_turn_attempt("T1") is False
    assert st.count_turn_attempt("Tunknown") is False
    st.record_say_text("T1", "после закрытия")
    assert st.turn_info("T1")["say_text"] == "заказ отправлен вчера"


def test_close_all_open_turns_clears_transient_say_fields(tmp_path):
    """r8 #832 P2: startup close of a crashed open turn drops say_text and counters."""
    st = store.Store(tmp_path / "state.db")
    st.open_turn("T1", "general", [["C1", "1.0"]], authority="task")
    st.record_say_text("T1", "ответ после доставки")
    st.count_turn_attempt("T1")
    st.close_all_open_turns(now="2026-12-13")
    info = st.turn_info("T1")
    assert info["closed"] and info["say_text"] is None
    assert info["say_text_count"] == 0 and info["say_attempts"] == 0


def test_closed_turn_say_text_is_cleared_and_startup_sweeps_leftovers(tmp_path):
    """r7 #832 P2: say_text is transient — cleared after the turn; listener startup sweeps leftovers."""
    path = tmp_path / "state.db"
    st = store.Store(path)
    st.open_turn("T1", "general", [["C1", "1.0"]], authority="task")
    st.record_say_text("T1", "ответ")
    st.clear_turn_say_text("T1")
    assert st.turn_info("T1")["say_text"] is None and st.turn_info("T1")["say_text_count"] == 0
    st.close_turn("T1")
    with st._lock:
        st._db.execute(
            "UPDATE turn_targets SET say_text = 'legacy', say_text_count = 1, say_attempts = 3 "
            "WHERE turn_id = 'T1'",
        )
        st._db.commit()
    st.sweep_closed_turn_say_fields()
    info = st.turn_info("T1")
    assert info["say_text"] is None and info["say_attempts"] == 0


def test_r14_regression_second_store_open_keeps_closed_turn_say_attempts(tmp_path):
    """Given r14 REGRESSION store.py:569: a closed turn has say_attempts>0, When
    another process opens the same db (wrapup between settlement), Then
    say_attempts are preserved — only listener startup may sweep them."""
    path = tmp_path / "state.db"
    st = store.Store(path)
    st.open_turn("T1", "general", [["C1", "1.0"]], authority="task")
    assert st.count_turn_attempt("T1")
    st.close_turn("T1")
    assert st.turn_info("T1")["say_attempts"] == 1
    reopened = store.Store(path)
    assert reopened.turn_info("T1")["say_attempts"] == 1


def test_given_merge_base_handoff_db_when_reopened_then_complaint_table_unchanged(tmp_path):
    # Rollback safety: merge-base and live release use site_complaint_handoffs;
    # this branch must open the same db without renaming or copying the table.
    path = tmp_path / "hh" / "state.db"
    key = ("C-SITE", "1234567890.010000", "1234567890.010000")
    st = store.Store(path)
    assert st.claim_site_owner_handoff(key)
    st.record_site_owner_handoff(key)
    tables = {
        row[0] for row in st._db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'site_%handoffs'",
        ).fetchall()
    }
    assert tables == {"site_complaint_handoffs"}
    reopened = store.Store(path)
    assert reopened.site_owner_handoff_delivered(key)
    assert reopened.claim_site_owner_handoff(key) is False
    tables2 = {
        row[0] for row in reopened._db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'site_%handoffs'",
        ).fetchall()
    }
    assert tables2 == {"site_complaint_handoffs"}


def test_migration_creates_the_inbox_on_a_live_state_db(tmp_path):
    # r7-A: a state.db written before the inbox exists must gain the table
    # and its unique index on the next open — no data loss, idempotent — and
    # the old claims keep deduping against the new intake.
    st = make(tmp_path)
    st.claim_event("E-OLD")
    st.claim_message("C1", "10.0")
    st._db.execute("DROP INDEX inbox_channel_ts")
    st._db.execute("DROP TABLE inbox")  # the pre-r7-A schema
    st._db.commit()
    reopened = make(tmp_path)  # the next listener start migrates in place
    assert reopened.inbox_put("E-NEW", {"channel": "C2", "ts": "20.0"}) is True
    assert reopened.claim_event("E-OLD") is False  # the old claims survived
    assert reopened.message_claimed("C1", "10.0") is True
    again = make(tmp_path)  # idempotent: a second open changes nothing
    assert again.inbox_count() == 1 and again.claim_event("E-OLD") is False


def test_inbox_put_rolls_back_when_the_commit_loses_its_race(tmp_path):
    # r8 review: a second connection holding a READ transaction lets the
    # INSERT succeed but blocks the COMMIT. The failure must propagate
    # within the short busy timeout AND leave no open transaction behind:
    # the uncommitted row must not be visible on the shared connection
    # (its own writes are visible to itself) and must not ride along with
    # a later operation's commit.
    st = make(tmp_path)
    assert st.inbox_put("E-WARM", {"channel": "C1", "ts": "1.0"}, now=1.0) is True
    other = sqlite3.connect(tmp_path / "hh" / "state.db")
    other.execute("BEGIN")
    other.execute("SELECT COUNT(*) FROM inbox").fetchone()
    started = time.monotonic()
    try:
        with pytest.raises(sqlite3.OperationalError):
            st.inbox_put("E-RACE", {"channel": "C1", "ts": "2.0"}, now=2.0)
        assert time.monotonic() - started < 2.5
    finally:
        other.rollback()
        other.close()
    assert st.inbox_pending("C1", "2.0") is False  # rolled back, not merely uncommitted
    assert st.inbox_put("E-NEXT", {"channel": "C1", "ts": "3.0"}, now=3.0) is True
    assert st.inbox_pending("C1", "2.0") is False  # the later commit carried no passenger


def test_in_memory_store_leaves_no_turn_lock_dir(tmp_path, monkeypatch):
    # The in-memory store exists in one process only, so its turn lock needs no
    # file: a lock directory in the process cwd dirtied every test worktree.
    monkeypatch.chdir(tmp_path)
    st = store.Store(Path(":memory:"))
    with st.turn_post_lock("turn-1"):
        pass
    st.close_turn("turn-1", now="2026-12-15T00:00:00+00:00")
    assert not (tmp_path / "turn-post-locks").exists()


def test_in_memory_turn_lock_serializes_same_turn_and_not_other_turns():
    st = store.Store(Path(":memory:"))
    order = []
    started = threading.Event()

    def same_turn():
        started.wait(1)
        with st.turn_post_lock("turn-1"):
            order.append("same")

    def other_turn():
        started.wait(1)
        with st.turn_post_lock("turn-2"):
            order.append("diff")

    with st.turn_post_lock("turn-1"):
        started.set()
        t_diff = threading.Thread(target=other_turn)
        t_diff.start()
        t_diff.join(1)
        assert not t_diff.is_alive()  # a different turn id does not block
        assert order == ["diff"]
        t_same = threading.Thread(target=same_turn)
        t_same.start()
        time.sleep(0.1)
        assert t_same.is_alive()  # the same turn id waits while the lock is held
    t_same.join(1)
    assert order == ["diff", "same"]


def test_file_backed_store_keeps_turn_lock_next_to_db(tmp_path):
    st = store.Store(tmp_path / "hh" / "state.db")
    lock_dir = tmp_path / "hh" / "turn-post-locks"
    name = hashlib.sha256(b"turn-1").hexdigest()
    with st.turn_post_lock("turn-1"):
        assert (lock_dir / name).exists()
    assert (lock_dir / name).exists()
    assert not (tmp_path / "turn-post-locks").exists()
