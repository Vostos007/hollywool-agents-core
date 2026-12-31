"""Persistent state for H_H in one sqlite file (default ~/.local/state/hh/state.db).

Tables:
- inbox: the durable intake (r7-A): every events_api envelope lands here in ONE
  local transaction before the Socket Mode ack; a single worker drains it
  oldest-first through the admission path. The event_key PRIMARY KEY and a
  unique (channel, ts, kind) index (r8) make a redelivery or a catch-up copy
  one row, while the plain `message` copy and the `app_mention` copy of one
  message stay two rows (the admission-level channel+ts claim keeps the
  message to one turn);
- events: Socket Mode event_id claims, so redelivery never duplicates work;
- messages: channel+ts claims, so the same message delivered twice under two
  event ids (app_mention + message) is handled once;
- admission_provenance: immutable attribution of every VERIFIED admission,
  keyed by (channel, ts) and written in the same transaction as the message
  claim (PR-1a): human user id, computed role, subtype, presence flags of
  bot_id/app_id/bot_profile, the code-decided complaint class and the event
  id. Never updated after insert; a conflicting second insert refuses the
  whole admission (fail closed);
- work_items: PR-1b slice 1 — one work item per created ticket (UNIQUE on
  channel+thread_ts), states queued → working → proposed | failed | refused
  (the column carries no CHECK so later slices can extend the machine);
  one row in `working` at a time across the bot (claim_work_run);
- threads: threads the bot took part in (it posted or acked there), plus the
  profile that served the thread, the trusted record for mention-free follow-ups;
  reply_cursor (r7-B) is each thread's own durable catch-up cursor: the ts of
  the message that made the bot join (the trigger), advanced page by page by
  the catch-up walk of conversations.replies;
- cache:  normalized question -> answer per user, channel and thread, 10 minute TTL;
- queue:  events waiting for a profile's turn (events during a turn are batched),
  with the number of attempts already started for each row; a turn is one
  thread (r7-C) and settle_turn settles all of its rows in ONE transaction
  (delete the delivered, attempts+1 the failed, move the exhausted to
  failed_requests);
- failed_requests: requests dropped after their attempts ran out, counts only
  (no message text), so `status` can show them;
- catchup_resume: per-channel resume point of a capped history walk;
- sessions: one session per (profile, authority, MSK date); turn count drives -p vs --resume;
- turn_targets: per-turn trusted posting targets for hh-say (resolved by the
  listener, never by the model; a target may carry its slot's verified author
  as a third element for --mention-author) and the count of posts made for
  the turn.

Socket Mode runs its handler on its own threads while the turn runner holds
the same store, so every operation is serialized by one lock and the
connection is opened with check_same_thread=False.
"""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from tools.hh import adjust
from tools.hh.classify import CLASSES
from tools.hh.routing import session_authority

logger = logging.getLogger("hh")

CACHE_TTL_S = 600  # identical question from the same user within 10 minutes

# The roles a verified human admission can carry (roles.Role values).
PROVENANCE_ROLES = frozenset({"extended", "limited"})

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
    event_key    TEXT PRIMARY KEY,
    channel      TEXT NOT NULL,
    ts           TEXT NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'plain',
    thread_ts    TEXT,
    user         TEXT,
    payload_json TEXT NOT NULL,
    received_at  REAL NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    handoff_sent TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS heartbeat (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    beat_at REAL NOT NULL,
    busy_until REAL,
    work_busy_until REAL,
    work_runs_stopped INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS work_runs_control_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    at        REAL NOT NULL,
    user_id   TEXT NOT NULL,
    stopped   INTEGER NOT NULL
);
-- Slice 4: one row per successful claim_work_run — the daily launch
-- budget's counter (claims of the current Europe/Paris day).
CREATE TABLE IF NOT EXISTS work_claims (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      REAL NOT NULL,
    item_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    seen_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    channel TEXT NOT NULL,
    ts      TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (channel, ts)
);
CREATE TABLE IF NOT EXISTS threads (
    channel   TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    profile   TEXT,
    served_at REAL,
    reply_cursor TEXT,
    trigger_ts TEXT,
    PRIMARY KEY (channel, thread_ts)
);
-- Legacy thread-only claims cannot be attributed to a specific staff message.
CREATE TABLE IF NOT EXISTS site_complaint_handoffs (
    channel TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    trigger_ts TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (channel, thread_ts, trigger_ts)
);
CREATE TABLE IF NOT EXISTS cache (
    user      TEXT NOT NULL,
    channel   TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    question  TEXT NOT NULL,
    answer    TEXT NOT NULL,
    created   REAL NOT NULL,
    PRIMARY KEY (user, channel, thread_ts, question)
);
CREATE TABLE IF NOT EXISTS queue (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    profile  TEXT NOT NULL,
    payload  TEXT NOT NULL,
    created  TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
    profile   TEXT NOT NULL,
    authority TEXT NOT NULL,
    day       TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    turns     INTEGER NOT NULL DEFAULT 0,
    channel_read INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (profile, authority, day)
);
CREATE TABLE IF NOT EXISTS wrapup_notifications (
    profile TEXT NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (profile, day)
);
CREATE TABLE IF NOT EXISTS turn_targets (
    turn_id   TEXT PRIMARY KEY,
    profile   TEXT NOT NULL,
    targets   TEXT NOT NULL,
    authority TEXT NOT NULL DEFAULT 'unknown',
    opened_at TEXT NOT NULL,
    posts     INTEGER NOT NULL DEFAULT 0,
    summary_delivered INTEGER NOT NULL DEFAULT 0,
    reads     INTEGER NOT NULL DEFAULT 0,
    ops_notice INTEGER NOT NULL DEFAULT 0,
    ops_owner_alert TEXT,
    trigger_ts TEXT,
    complaint TEXT NOT NULL DEFAULT '',
    ops_alert_attempts INTEGER NOT NULL DEFAULT 0,
    say_attempts INTEGER NOT NULL DEFAULT 0,
    say_text TEXT,
    say_text_count INTEGER NOT NULL DEFAULT 0,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS turn_threads (
    turn_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    ts      TEXT NOT NULL,
    PRIMARY KEY (turn_id, channel, ts)
);
CREATE TABLE IF NOT EXISTS ops_restart (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    claimed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS adjust_proposals (
    op_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    payload TEXT NOT NULL,
    channel TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    proposal_ts TEXT,
    proposer_turn TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'pending', 'approved', 'executing', 'void', 'expired', 'failed',
                                         'succeeded')),
    approver TEXT,
    result TEXT
);
CREATE INDEX IF NOT EXISTS adjust_proposals_thread ON adjust_proposals (channel, thread_ts, state);
CREATE TABLE IF NOT EXISTS catchup_watermarks (
    channel   TEXT PRIMARY KEY,
    watermark INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS catchup_resume (
    channel       TEXT PRIMARY KEY,
    resume_latest INTEGER NOT NULL,
    high_mark     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS failed_requests (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    profile  TEXT NOT NULL,
    event_id TEXT NOT NULL,
    reason   TEXT NOT NULL,
    created  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quiet_retry_spent (
    event_id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS admission_provenance (
    channel   TEXT NOT NULL,
    ts        TEXT NOT NULL,
    user      TEXT NOT NULL,
    role      TEXT NOT NULL,
    subtype   TEXT,
    cls       TEXT NOT NULL,
    has_bot_id    INTEGER NOT NULL,
    has_app_id    INTEGER NOT NULL,
    has_bot_profile INTEGER NOT NULL,
    event_id  TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    PRIMARY KEY (channel, ts)
);
CREATE TABLE IF NOT EXISTS watch_route (
    channel    TEXT NOT NULL,
    ts         TEXT NOT NULL,
    thread_ts  TEXT NOT NULL,
    route      TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'new',
    missing    TEXT NOT NULL DEFAULT '',
    text       TEXT NOT NULL DEFAULT '',
    answer     TEXT NOT NULL DEFAULT '',
    owner_dm   TEXT,
    owner_dm_ts TEXT,
    bus_issue  INTEGER,
    bus_state  TEXT NOT NULL DEFAULT '',
    bus_created_at REAL,
    bus_asked_at REAL,
    bus_pr     TEXT NOT NULL DEFAULT '',
    question   TEXT NOT NULL DEFAULT '',
    attempts   INTEGER NOT NULL DEFAULT 0,
    next_at    REAL NOT NULL DEFAULT 0,
    asks       INTEGER NOT NULL DEFAULT 0,
    retriage   INTEGER NOT NULL DEFAULT 0,
    bus_pending TEXT NOT NULL DEFAULT '',
    bus_retry_n INTEGER NOT NULL DEFAULT 0,
    bus_retry_at REAL NOT NULL DEFAULT 0,
    history    TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL,
    PRIMARY KEY (channel, ts)
);
CREATE TABLE IF NOT EXISTS watch_owner_threads (
    dm_channel TEXT NOT NULL,
    dm_ts      TEXT NOT NULL,
    channel    TEXT NOT NULL,
    ts         TEXT NOT NULL,
    at         REAL NOT NULL,
    PRIMARY KEY (dm_channel, dm_ts)
);
CREATE TABLE IF NOT EXISTS watch_posts (
    channel   TEXT NOT NULL,
    ts        TEXT NOT NULL,
    kind      TEXT NOT NULL,
    target    TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    at        REAL NOT NULL,
    PRIMARY KEY (channel, ts, kind)
);
"""

BUS_COLUMNS = (("bus_issue", "INTEGER"), ("bus_state", "TEXT NOT NULL DEFAULT ''"),
               ("bus_created_at", "REAL"), ("bus_asked_at", "REAL"), ("bus_pr", "TEXT NOT NULL DEFAULT ''"))

# Watch mode (owner decision 26.11.2026): candidates waiting for their
# triage batch, the owner's durable queue (dedup by channel+ts of the first
# message of a batch) and the one-off "watch enabled at" mark that bounds the
# catch-up history. No Slack text beyond the clipped candidate payload is kept,
# and the payload row is deleted in the same transaction that settles it.
WATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_meta (
    key   TEXT PRIMARY KEY,
    value REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS watch_pending (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    channel   TEXT NOT NULL,
    ts        TEXT NOT NULL,
    batch_key TEXT NOT NULL,
    queued_at REAL NOT NULL,
    payload   TEXT NOT NULL,
    UNIQUE (channel, ts)
);
CREATE TABLE IF NOT EXISTS watch_counters (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS watch_queue (
    channel     TEXT NOT NULL,
    ts          TEXT NOT NULL,
    who         TEXT NOT NULL,
    summary     TEXT NOT NULL,
    permalink   TEXT NOT NULL,
    route       TEXT NOT NULL,
    urgency     TEXT NOT NULL,
    created_at  REAL NOT NULL,
    state       TEXT NOT NULL DEFAULT 'open',
    digested_at REAL,
    sent_at     REAL,
    sent_kind   TEXT,
    send_attempts INTEGER NOT NULL DEFAULT 0,
    last_attempt_at REAL,
    PRIMARY KEY (channel, ts)
);
"""

TICKETS_SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    channel   TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    repo      TEXT NOT NULL,
    cls       TEXT NOT NULL,
    state     TEXT NOT NULL CHECK (state IN ('claimed', 'creating', 'uncertain', 'created', 'failed')),
    issue     INTEGER,
    reason    TEXT,
    claimed_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (channel, thread_ts)
);
"""

# PR-1b slice 1. `state` carries NO CHECK constraint on purpose: later
# slices add approved/merging/deploying/verifying/done without a migration.
# The legal states are pinned by the store methods that write them
# (WORK_ITEM_STATES here for readers/tests); every transition is a guarded
# UPDATE from exactly one expected source state.
WORK_ITEM_STATES = frozenset({
    "queued", "working", "proposed", "failed", "refused",
    # slice 2: terminal outcomes of the verdict / freshness gates — a
    # no-change verdict (nothing to build or publish) and a cancelled item
    # (the issue closed before launch or publication).
    "no-change", "cancelled",
    # future slices (buttons, merge, deploy, verify): reachable only through
    # new store methods, never by writing the column from outside.
    "approved", "merging", "deploying", "verifying", "done",
})

WORK_ITEMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS work_items (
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
    job           TEXT,
    built_at      REAL,
    built_sha     TEXT,
    push_attempts INTEGER NOT NULL DEFAULT 0,
    turn_deadline REAL,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    UNIQUE (channel, thread_ts)
)
"""


LEAD_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_runs (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    risk INTEGER NOT NULL DEFAULT 5,
    state TEXT NOT NULL CHECK (state IN ('queued', 'working', 'waiting_staff', 'waiting_svetlana', 'done', 'failed', 'handed_off')),
    steps INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    session_id TEXT NOT NULL,
    session_attempted INTEGER NOT NULL DEFAULT 0,
    latest_human_ts INTEGER NOT NULL DEFAULT 0,
    last_human_ts INTEGER NOT NULL DEFAULT 0,
    deadline REAL,
    external_action TEXT,
    result TEXT NOT NULL DEFAULT '{}',
    site_status TEXT NOT NULL DEFAULT 'not_applied',
    reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (channel, thread_ts)
)
"""


# The way back from a closed issue to the staff thread (tools/hh/cases.py).
# One row per ticket thread; watch-mode questions are not cases.
CASES_SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    channel     TEXT NOT NULL,
    thread_ts   TEXT NOT NULL,
    repo        TEXT NOT NULL,
    issue       INTEGER,
    state       TEXT NOT NULL DEFAULT 'open',
    worker      INTEGER NOT NULL DEFAULT 1,
    ack_due     INTEGER NOT NULL DEFAULT 0,  -- "handed over" is owed to staff until it is said
    later       INTEGER NOT NULL DEFAULT 0,  -- the thread got a message after its ticket
    sending     TEXT,                        -- the owed answer {id, at, seen}; lost: no post of it is under way, else the thread tells its fate
    spent       TEXT NOT NULL DEFAULT '[]',  -- GitHub ids of the answers that a delivery has settled
    answered_at REAL,                        -- GitHub time of the delivered one
    created_at  REAL NOT NULL,
    tried_at    REAL,
    seen_at     REAL,
    raised_at   REAL,
    raised_why  TEXT,
    closed_at   REAL,
    trigger_ts  TEXT,                        -- the complaint its issue was filed for; NULL: not known (older, or hh-ticket)
    PRIMARY KEY (channel, thread_ts)
)
"""

# #1248: one row per staff word in a thread handed off while its case was open. It stays until the
# coordinator was told (raised) and staff saw the ack of its series (ack is not 'due').
CASE_WORDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS case_words (
    channel     TEXT NOT NULL,
    thread_ts   TEXT NOT NULL,
    ts          TEXT NOT NULL,
    received_at REAL NOT NULL,
    raised      INTEGER NOT NULL DEFAULT 0,
    ack         TEXT NOT NULL,               -- 'due', 'done', or 'series': another word of the series has it
    ack_tried_at REAL NOT NULL,
    PRIMARY KEY (channel, ts)
)
"""


def normalize_question(text: str) -> str:
    return " ".join(text.split()).casefold()


def _slack_ts(now: float) -> str:
    """The Slack ts string of an epoch float ("secs.micros", exact microseconds)."""
    micros = round(now * 1e6)
    return f"{micros // 1_000_000}.{micros % 1_000_000:06d}"


def _valid_ts(ts: object) -> str | None:
    """A shape-valid Slack ts string, or None — free text never becomes a cursor."""
    if not isinstance(ts, str) or not ts:
        return None
    parts = ts.split(".")
    if len(parts) > 2 or not parts[0].isdigit():
        return None
    fraction = parts[1] if len(parts) > 1 else ""
    if fraction and not fraction.isdigit():
        return None
    return ts


def next_day(day: str) -> str:
    """The calendar day after `day` (ISO dates)."""
    return (datetime.date.fromisoformat(day) + datetime.timedelta(days=1)).isoformat()


def epoch_from_day(value: object) -> float | None:
    """Epoch seconds of an ISO date/datetime string, or None for junk.

    A date without a time counts as its midnight UTC: the caller only needs a
    timestamp good to a day (the catch-up thread window is 7 days wide), and
    a host-timezone reading would make the result depend on the machine.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.timestamp()


class Store:
    def __init__(self, path: Path, *, now: float | None = None) -> None:
        if path != Path(":memory:"):
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.parent.chmod(0o700)
        self._lock = threading.Lock()
        memory = path == Path(":memory:")
        # An in-memory database lives only in this process, so its turn lock
        # needs no file: serialize per turn id instead (no turn-post-locks/
        # in the process cwd). The file-backed store keeps its lock directory
        # next to the database so separate processes still serialize.
        self._turn_lock_dir = None if memory else path.parent / "turn-post-locks"
        self._turn_locks: dict[str, threading.Lock] = {}
        self._turn_locks_guard = threading.Lock()
        self._migration_now = time.time() if now is None else now
        database = f"file:hh-{uuid.uuid4().hex}?mode=memory&cache=shared" if memory else path
        self._db = sqlite3.connect(database, uri=memory, check_same_thread=False)
        self._inbox_db = sqlite3.connect(database, uri=memory, timeout=1, isolation_level=None,
                                         check_same_thread=False)
        self._inbox_lock = threading.Lock()
        # Legacy sessions mixed authorities: retain them without resuming them.
        # Serialize concurrent migrations.
        columns = self._db.execute("PRAGMA table_info(sessions)").fetchall()
        if columns and not any(column[1] == "authority" for column in columns):
            self._db.execute("BEGIN IMMEDIATE")
            try:
                columns = self._db.execute("PRAGMA table_info(sessions)").fetchall()
                if not any(column[1] == "authority" for column in columns):
                    self._db.execute("ALTER TABLE sessions RENAME TO sessions_legacy_migration")
                    self._db.execute("""CREATE TABLE sessions (
                        profile TEXT NOT NULL, authority TEXT NOT NULL, day TEXT NOT NULL,
                        opened_at TEXT NOT NULL, closed_at TEXT, turns INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (profile, authority, day))""")
                    self._db.execute("""INSERT INTO sessions
                        SELECT profile, 'legacy', day, opened_at, closed_at, turns
                        FROM sessions_legacy_migration""")
                    self._db.execute("DROP TABLE sessions_legacy_migration")
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        self._db.executescript(SCHEMA)
        self._db.executescript(WATCH_SCHEMA)
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._migrate_tickets()
            self._migrate_work_items()
            self._db.execute(CASES_SCHEMA)
            self._db.execute(CASE_WORDS_SCHEMA)
            self._migrate_lead_runs()
            heartbeat_columns = self._db.execute("PRAGMA table_info(heartbeat)").fetchall()
            if not any(column[1] == "busy_until" for column in heartbeat_columns):
                # Finding R2-2: the single-row heartbeat also carries the
                # in-flight turn window the watchdog reads.
                self._db.execute("ALTER TABLE heartbeat ADD COLUMN busy_until REAL")
            if not any(column[1] == "work_busy_until" for column in heartbeat_columns):
                # PR-1b R2 fix 6: the dispatcher's OWN busy window — a separate
                # column so a background work turn can never wipe (or be wiped
                # by) an active regular model turn's window.
                self._db.execute("ALTER TABLE heartbeat ADD COLUMN work_busy_until REAL")
            if not any(column[1] == "work_runs_stopped" for column in heartbeat_columns):
                self._db.execute(
                    "ALTER TABLE heartbeat ADD COLUMN work_runs_stopped INTEGER NOT NULL DEFAULT 0"
                )
            watch_columns = {c[1] for c in self._db.execute("PRAGMA table_info(watch_queue)").fetchall()}
            for name, ddl in (("sent_at", "REAL"), ("sent_kind", "TEXT"),
                              ("send_attempts", "INTEGER NOT NULL DEFAULT 0"),
                              ("last_attempt_at", "REAL")):
                if name not in watch_columns:
                    # The owner digest (task #65): a sent mark per queue item.
                    self._db.execute(f"ALTER TABLE watch_queue ADD COLUMN {name} {ddl}")
            route_columns = {c[1] for c in self._db.execute("PRAGMA table_info(watch_route)").fetchall()}
            for name, ddl in BUS_COLUMNS:
                if name not in route_columns:
                    # Stage 3 (orca-bus loop): the issue of a `bus` item and its state.
                    self._db.execute(f"ALTER TABLE watch_route ADD COLUMN {name} {ddl}")
            for name, ddl in (("question", "TEXT NOT NULL DEFAULT ''"),
                              ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                              ("next_at", "REAL NOT NULL DEFAULT 0"),
                              ("asks", "INTEGER NOT NULL DEFAULT 0"),
                              ("retriage", "INTEGER NOT NULL DEFAULT 0")):
                if name not in route_columns:
                    # Review #68 (B2, p.7): the owner question's draft, attempts and back-off.
                    self._db.execute(f"ALTER TABLE watch_route ADD COLUMN {name} {ddl}")
            for name, ddl in (("bus_pending", "TEXT NOT NULL DEFAULT ''"),
                              ("bus_retry_n", "INTEGER NOT NULL DEFAULT 0"),
                              ("bus_retry_at", "REAL NOT NULL DEFAULT 0")):
                if name not in route_columns:
                    # Review #72 p.9: the owner's answer that gh failed to apply, retried later.
                    self._db.execute(f"ALTER TABLE watch_route ADD COLUMN {name} {ddl}")
            columns = self._db.execute("PRAGMA table_info(turn_targets)").fetchall()
            if not any(column[1] == "authority" for column in columns):
                self._db.execute("ALTER TABLE turn_targets ADD COLUMN authority TEXT NOT NULL DEFAULT 'unknown'")
            if not any(column[1] == "summary_delivered" for column in columns):
                self._db.execute("ALTER TABLE turn_targets ADD COLUMN summary_delivered INTEGER NOT NULL DEFAULT 0")
            if not any(column[1] == "reads" for column in columns):
                self._db.execute("ALTER TABLE turn_targets ADD COLUMN reads INTEGER NOT NULL DEFAULT 0")
            for name, ddl in (("ops_notice", "INTEGER NOT NULL DEFAULT 0"),
                              ("ops_owner_alert", "TEXT"), ("ops_alert_attempts", "INTEGER NOT NULL DEFAULT 0"),
                              ("trigger_ts", "TEXT"), ("complaint", "TEXT NOT NULL DEFAULT ''")):
                if not any(column[1] == name for column in columns):
                    self._db.execute(f"ALTER TABLE turn_targets ADD COLUMN {name} {ddl}")
            for name, ddl in (("say_attempts", "INTEGER NOT NULL DEFAULT 0"),
                              ("say_text", "TEXT"), ("say_text_count", "INTEGER NOT NULL DEFAULT 0")):
                # Round 6 #832: hh-say attempts vs delivered answer text.
                if not any(column[1] == name for column in columns):
                    self._db.execute(f"ALTER TABLE turn_targets ADD COLUMN {name} {ddl}")
            session_columns = self._db.execute("PRAGMA table_info(sessions)").fetchall()
            if not any(column[1] == "channel_read" for column in session_columns):
                self._db.execute("ALTER TABLE sessions ADD COLUMN channel_read INTEGER NOT NULL DEFAULT 0")
                for profile, authority, day, targets in self._db.execute(
                    "SELECT profile, authority, opened_at, targets FROM turn_targets WHERE reads = 1"
                ).fetchall():
                    slots = json.loads(targets)
                    if slots and len(slots[0]) >= 3:
                        self._db.execute(
                            "UPDATE sessions SET channel_read = 1 WHERE profile = ? AND authority = ? AND day = ?",
                            (profile, session_authority(authority, slots[0][2]), day),
                        )
            thread_columns = self._db.execute("PRAGMA table_info(threads)").fetchall()
            if thread_columns and not any(column[1] == "profile" for column in thread_columns):
                self._db.execute("ALTER TABLE threads ADD COLUMN profile TEXT")
            if thread_columns and not any(column[1] == "served_at" for column in thread_columns):
                self._db.execute("ALTER TABLE threads ADD COLUMN served_at REAL")
            if thread_columns and not any(column[1] == "reply_cursor" for column in thread_columns):
                self._db.execute("ALTER TABLE threads ADD COLUMN reply_cursor TEXT")
                self._backfill_thread_reply_cursor()
            # The live trigger reflects the legacy join time, not the walk bookmark.
            if thread_columns and not any(column[1] == "trigger_ts" for column in thread_columns):
                self._db.execute("ALTER TABLE threads ADD COLUMN trigger_ts TEXT")
                self._db.create_function("slack_ts", 1, _slack_ts)
                self._db.execute("""UPDATE threads SET trigger_ts = CASE WHEN served_at IS NULL
                                    THEN thread_ts ELSE slack_ts(served_at) END""")
            if thread_columns and not any(column[1] == "served_at" for column in thread_columns):
                self._backfill_thread_served_at()
            case_columns = self._db.execute("PRAGMA table_info(cases)").fetchall()
            if case_columns and not any(column[1] == "trigger_ts" for column in case_columns):
                self._db.execute("ALTER TABLE cases ADD COLUMN trigger_ts TEXT")
            queue_columns = self._db.execute("PRAGMA table_info(queue)").fetchall()
            if queue_columns and not any(column[1] == "attempts" for column in queue_columns):
                self._db.execute("ALTER TABLE queue ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            # r8: the inbox dedup key includes the event kind, so the plain
            # `message` copy and the `app_mention` copy of ONE Slack message
            # are two rows (whichever reaches the model wins the
            # admission-level channel+ts claim) instead of one row whose
            # winner may be the ignored copy. The index is created here, not
            # in SCHEMA: an old state.db has no `kind` column yet, and
            # executescript would fail creating an index over a missing
            # column before this migration could add it.
            inbox_columns = self._db.execute("PRAGMA table_info(inbox)").fetchall()
            if not any(column[1] == "handoff_sent" for column in inbox_columns):
                self._db.execute("ALTER TABLE inbox ADD COLUMN handoff_sent TEXT NOT NULL DEFAULT '[]'")
            if inbox_columns and not any(column[1] == "kind" for column in inbox_columns):
                self._db.execute("ALTER TABLE inbox ADD COLUMN kind TEXT NOT NULL DEFAULT 'plain'")
                # Pending rows are classified by their own stored payload.
                self._db.execute(
                    "UPDATE inbox SET kind = 'mention'"
                    " WHERE json_extract(payload_json, '$.type') = 'app_mention'")
            index_columns = [row[2] for row in self._db.execute("PRAGMA index_info(inbox_channel_ts)")]
            if index_columns and "kind" not in index_columns:
                self._db.execute("DROP INDEX inbox_channel_ts")
            self._db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS inbox_channel_ts ON inbox (channel, ts, kind)")
            self._migrate_cache_scope()
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise

    def record_heartbeat(self, *, now: float) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO heartbeat (singleton, beat_at) VALUES (1, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET beat_at = excluded.beat_at", (now,),
            )

    def set_busy_until(self, *, now: float, until: float) -> None:
        """Publish the watchdog grace window of one in-flight model turn (R2-2).

        The beat cannot move while the synchronous turn runs, so the turn
        writes its expected end (now + turn timeout + grace) up front; the
        watchdog treats the listener as alive until then. Round 4, review
        finding 1: the beat moves WITH the window, in the same transaction
        (the turn start is itself liveness), so the watchdog's clamp
        measures the window from the turn start - never from the previous
        beat, which used to cut the deadline below the published window.
        """
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO heartbeat (singleton, beat_at, busy_until) VALUES (1, ?, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET beat_at = excluded.beat_at, "
                "busy_until = excluded.busy_until", (now, until),
            )

    def beat_and_clear_busy(self, *, now: float) -> None:
        """Fresh beat and a closed window in ONE transaction (round 4, finding 2).

        The clear lands only together with a successful beat write: when the
        write fails, the (watchdog-clamped) window stays in place - never a
        stale beat with no window, which used to page mid-delivery. Only the
        REGULAR turn's window is cleared here; the dispatcher's work window
        lives in its own column (PR-1b R2 fix 6).
        """
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO heartbeat (singleton, beat_at, busy_until) VALUES (1, ?, NULL) "
                "ON CONFLICT(singleton) DO UPDATE SET beat_at = excluded.beat_at, "
                "busy_until = NULL", (now,),
            )

    def set_work_busy_until(self, *, now: float, until: float) -> None:
        """The dispatcher's OWN watchdog window for a running work turn (R2 fix 6).

        A separate column, never the regular turn's `busy_until`: a background
        work turn must not wipe (or be wiped by) an ACTIVE model turn's
        window. The beat moves with the window in the same transaction, the
        same shape set_busy_until uses.
        """
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO heartbeat (singleton, beat_at, work_busy_until) VALUES (1, ?, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET beat_at = excluded.beat_at, "
                "work_busy_until = excluded.work_busy_until", (now, until),
            )

    def beat_and_clear_work_busy(self, *, now: float) -> None:
        """Fresh beat and the closed WORK window in one transaction (R2 fix 6);
        the regular turn's `busy_until` is never touched here."""
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO heartbeat (singleton, beat_at, work_busy_until) VALUES (1, ?, NULL) "
                "ON CONFLICT(singleton) DO UPDATE SET beat_at = excluded.beat_at, "
                "work_busy_until = NULL", (now,),
            )

    def _migrate_tickets(self) -> None:
        schema = self._db.execute("SELECT sql FROM sqlite_master WHERE name = 'tickets'").fetchone()
        if schema is None:
            self._db.execute(TICKETS_SCHEMA)
        elif "'uncertain'" not in schema[0]:
            # SQLite cannot widen an existing CHECK in place.
            self._db.execute("ALTER TABLE tickets RENAME TO tickets_legacy_migration")
            self._db.execute(TICKETS_SCHEMA)
            self._db.execute("INSERT INTO tickets SELECT * FROM tickets_legacy_migration")
            self._db.execute("DROP TABLE tickets_legacy_migration")
        columns = self._db.execute("PRAGMA table_info(tickets)").fetchall()
        if not any(column[1] == "notice_attempts" for column in columns):
            # NULL: no notice owed. Legacy failures may already have been announced.
            self._db.execute("ALTER TABLE tickets ADD COLUMN notice_attempts INTEGER")
        if not any(column[1] == "adoption_misses" for column in columns):
            self._db.execute("ALTER TABLE tickets ADD COLUMN adoption_misses INTEGER NOT NULL DEFAULT 0")

    def _migrate_work_items(self) -> None:
        """PR-1b: the work_items table, additive and idempotent (like tickets).

        A fresh CREATE TABLE IF NOT EXISTS covers new installs; round 2 adds
        the launch journal columns (the `built` marker written after the
        imported bundle validated, the bounded push/PR retry counter) and
        round 3 adds `turn_deadline` (how long a `working` row may hold the
        single slot; legacy rows fall back to updated_at + the same window)
        with guarded ALTERs for tables created by earlier rounds; round 4
        adds `built_sha` (R4 fix 7: the VALIDATED tip persisted at `built`;
        every publish retry pushes exactly it and out/ is never re-read).
        The `job` column survives for legacy rows but is no longer written:
        the job identity is the dedicated worker uid (round 3 finding 3).
        The `state` column deliberately carries no CHECK so later slices
        can extend the state machine without rewriting history.
        """
        self._db.execute(WORK_ITEMS_SCHEMA)
        columns = self._db.execute("PRAGMA table_info(work_items)").fetchall()
        for name, ddl in (("job", "TEXT"), ("built_at", "REAL"),
                          ("built_sha", "TEXT"),
                          ("push_attempts", "INTEGER NOT NULL DEFAULT 0"),
                          ("turn_deadline", "REAL")):
            if not any(column[1] == name for column in columns):
                self._db.execute(f"ALTER TABLE work_items ADD COLUMN {name} {ddl}")

    def _migrate_cache_scope(self) -> None:
        """Scope answer cache keys by channel and thread (r7 #832).

        Legacy rows keyed only by user+question could replay a DM answer in a
        channel; they are dropped on rebuild rather than carried forward."""
        columns = {column[1] for column in self._db.execute("PRAGMA table_info(cache)").fetchall()}
        if not columns or {"channel", "thread_ts"} <= columns:
            return
        self._db.execute("ALTER TABLE cache RENAME TO cache_legacy_migration")
        self._db.execute("""CREATE TABLE cache (
            user TEXT NOT NULL, channel TEXT NOT NULL, thread_ts TEXT NOT NULL,
            question TEXT NOT NULL, answer TEXT NOT NULL, created REAL NOT NULL,
            PRIMARY KEY (user, channel, thread_ts, question))""")
        self._db.execute("DROP TABLE cache_legacy_migration")

    def _sweep_closed_turn_say_text(self) -> None:
        """Clear hh-say text left on closed turns after a crash (r7 #832 P2)."""
        self._db.execute(
            "UPDATE turn_targets SET say_text = NULL, say_text_count = 0, say_attempts = 0 "
            "WHERE closed_at IS NOT NULL AND (say_text IS NOT NULL OR say_attempts != 0)",
        )

    def sweep_closed_turn_say_fields(self) -> None:
        """Listener startup only (r14 #832): wipe transient hh-say fields on closed turns."""
        with self._lock, self._db:
            self._sweep_closed_turn_say_text()

    def _backfill_thread_served_at(self) -> int:
        """Give every pre-migration thread row the migration moment as served_at (P2, r4).

        A row recorded before the column existed carried no timestamp, so
        recent_served_threads never matched it and a reply missed yesterday in
        a thread the bot served was never recovered. The migration moment (the
        injected `now`) is used, never the root message date: a thread with an
        old root and a recent bot reply would otherwise fall out of the 7-day
        window before it was ever checked. Every pre-migration thread is thus
        checked for a full 7 days and then ages out through the normal window.
        Old history is still not replayed: replies are read only newer than the
        watermark. Runs inside the migration transaction; returns the number
        of rows filled.
        """
        cursor = self._db.execute(
            "UPDATE threads SET served_at = ? WHERE served_at IS NULL", (self._migration_now,)
        )
        return cursor.rowcount

    def _backfill_thread_reply_cursor(self) -> int:
        """Give every pre-r7-B thread row the migration moment as its reply_cursor.

        Replies older than the migration moment were covered (or knowingly
        skipped) by the old window scan and must not become requests after
        the upgrade; every reply newer than it is picked up by the first
        pass that walks the thread. The migration moment (the injected
        `now`), never the thread root, keeps old threads from replaying
        their whole history. Runs inside the migration transaction; returns
        the number of rows filled.
        """
        cursor = self._db.execute(
            "UPDATE threads SET reply_cursor = ? WHERE reply_cursor IS NULL",
            (_slack_ts(self._migration_now),),
        )
        return cursor.rowcount

    # --- adjustment persistence (not an authorization decision) -----------
    def _insert_adjust(self, proposal: dict, state: str) -> None:
        self._db.execute(
            """INSERT INTO adjust_proposals
               (op_id, fingerprint, payload, channel, thread_ts, proposal_ts,
                proposer_turn, created_at, expires_at, state)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (proposal['op_id'], proposal['fingerprint'], json.dumps(proposal['payload'], ensure_ascii=False),
             proposal['channel'], proposal['thread_ts'], proposal.get('proposal_ts'), proposal['proposer_turn'],
             proposal['created_at'], proposal['expires_at'], state),
        )

    def create_adjust_proposal(self, proposal: dict) -> None:
        """Insert a pending row as given, opening no generation; live proposals
        go through reserve_adjust_proposal + activate_adjust_proposal."""
        with self._lock:
            self._insert_adjust(proposal, 'pending')
            self._db.commit()

    def reserve_adjust_proposal(self, proposal: dict) -> list[str]:
        """Open the thread's next proposal generation before its Slack post: in one
        transaction (across processes) void the live ones and insert this one
        reserved, which no approval can claim. Returns the voided op ids."""
        with self._lock:
            self._db.commit()
            self._db.execute('BEGIN IMMEDIATE')
            try:
                where = "channel = ? AND thread_ts = ? AND state IN ('reserved', 'pending')"
                thread = (proposal['channel'], proposal['thread_ts'])
                voided = [row[0] for row in self._db.execute(
                    f"SELECT op_id FROM adjust_proposals WHERE {where}", thread).fetchall()]
                self._db.execute(f"UPDATE adjust_proposals SET state = 'void' WHERE {where}", thread)
                self._insert_adjust(proposal | {'proposal_ts': None}, 'reserved')
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        return voided

    def activate_adjust_proposal(self, op_id: str, proposal_ts: str) -> bool:
        """reserved -> pending with its Slack ts, once; False when it was voided meanwhile."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE adjust_proposals SET state = 'pending', proposal_ts = ? WHERE op_id = ? AND state = 'reserved'",
                (proposal_ts, op_id),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def _adjust_rows(self, where: str, params: tuple) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                f"""SELECT op_id, fingerprint, payload, channel, thread_ts, proposal_ts,
                          proposer_turn, created_at, expires_at, state, approver, result
                   FROM adjust_proposals WHERE {where}""",
                params,
            ).fetchall()
        keys = ('op_id', 'fingerprint', 'payload', 'channel', 'thread_ts', 'proposal_ts',
                'proposer_turn', 'created_at', 'expires_at', 'state', 'approver', 'result')
        result = [dict(zip(keys, row)) for row in rows]
        for row in result:
            try:
                row['payload'] = json.loads(row['payload'])
            except ValueError:
                row['payload'] = None  # a corrupted row can never pass the fingerprint check
        return result

    def pending_adjust_proposals(self, channel: str, thread_ts: str) -> list[dict]:
        return self._adjust_rows("channel = ? AND thread_ts = ? AND state = 'pending'", (channel, thread_ts))

    def adjust_proposal(self, op_id: str) -> dict | None:
        rows = self._adjust_rows("op_id = ?", (op_id,))
        return rows[0] if rows else None

    def void_adjust_proposal(self, op_id: str) -> bool:
        with self._lock:
            cursor = self._db.execute(
                "UPDATE adjust_proposals SET state = 'void' WHERE op_id = ? AND state IN ('reserved', 'pending')",
                (op_id,))
            self._db.commit()
            return cursor.rowcount == 1

    def finish_adjust(self, op_id: str, state: str, result: str) -> bool:
        """executing -> succeeded/failed, once."""
        if state not in ('succeeded', 'failed'):
            raise ValueError(state)
        with self._lock:
            cursor = self._db.execute(
                "UPDATE adjust_proposals SET state = ?, result = ? WHERE op_id = ? AND state = 'executing'",
                (state, result, op_id),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def claim_adjust_execution(self, op_id: str, approver: str, *, channel: str, proposal_ts: str,
                               now: float) -> bool:
        """Atomic claim of exactly this op_id on its proposal message (channel, proposal_ts)
        while it is pending; the caller must separately enforce every approval rule."""
        with self._lock:
            self._db.commit()
            self._db.execute('BEGIN IMMEDIATE')
            try:
                self._db.execute(
                    "UPDATE adjust_proposals SET state = 'expired' WHERE op_id = ? AND state = 'pending' AND expires_at <= ?",
                    (op_id, now),
                )
                row = self._db.execute(
                    """SELECT fingerprint, payload, thread_ts FROM adjust_proposals
                       WHERE op_id = ? AND channel = ? AND proposal_ts = ? AND state = 'pending'""",
                    (op_id, channel, proposal_ts),
                ).fetchone()
                if row is None:
                    self._db.commit()
                    return False
                fingerprint, payload_json, thread_ts = row
                count = self._db.execute(
                    """SELECT COUNT(*) FROM adjust_proposals WHERE channel = ? AND thread_ts = ?
                       AND state IN ('reserved', 'pending')""",
                    (channel, thread_ts),
                ).fetchone()[0]
                try:
                    data = json.loads(payload_json)
                    expected = adjust.fingerprint(op_id=op_id, channel=channel, thread_ts=thread_ts, **data)
                except (ValueError, TypeError):
                    expected = None
                if count != 1 or expected != fingerprint:
                    self._db.commit()
                    return False
                cursor = self._db.execute(
                    """UPDATE adjust_proposals SET state = 'executing', approver = ?
                       WHERE op_id = ? AND proposal_ts = ? AND state = 'pending' AND expires_at > ?""",
                    (approver, op_id, proposal_ts, now),
                )
                self._db.commit()
                return cursor.rowcount == 1
            except Exception:
                self._db.rollback()
                raise

    # --- event dedupe -----------------------------------------------------
    def claim_event(self, event_id: str, now: str = "") -> bool:
        """True once per event_id; False on every redelivery, even after a restart."""
        with self._lock:
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO events (event_id, seen_at) VALUES (?, ?)",
                (event_id, now),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def claim_message(self, channel: str, ts: str, now: str = "") -> bool:
        """True once per (channel, ts): one message, two event ids, one turn.

        Slack delivers a mentioned message as app_mention and as message with
        different event_ids; the event_id claim alone would answer twice.
        """
        with self._lock:
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO messages (channel, ts, seen_at) VALUES (?, ?, ?)",
                (channel, ts, now),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def message_claimed(self, channel: str, ts: str) -> bool:
        """True when this channel+ts was already claimed. Does not claim it."""
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM messages WHERE channel = ? AND ts = ?",
                (channel, ts),
            ).fetchone()
        return row is not None

    # --- immutable admission provenance (PR-1a) ----------------------------
    def admission_provenance(self, channel: str, ts: str) -> dict | None:
        """The immutable attribution row of a VERIFIED admission, or None.

        None for an absent row AND for a malformed one (fail closed): a row
        whose user/role/flags/class/event id do not hold their contract
        shapes proves nothing and must never satisfy a gate that reads it.
        The row is written once in the admission transaction and never
        updated, so reading it twice (before and after a restart) yields
        the same answer.
        """
        with self._lock:
            row = self._db.execute(
                """SELECT user, role, subtype, cls, has_bot_id, has_app_id, has_bot_profile,
                          event_id, recorded_at
                   FROM admission_provenance WHERE channel = ? AND ts = ?""",
                (channel, ts),
            ).fetchone()
        if row is None:
            return None
        user, role, subtype, cls, has_bot_id, has_app_id, has_bot_profile, event_id, recorded_at = row
        if not (isinstance(user, str) and user
                and role in PROVENANCE_ROLES
                and (subtype is None or (isinstance(subtype, str) and subtype))
                and cls in CLASSES
                and all(isinstance(flag, int) and flag in (0, 1)
                        for flag in (has_bot_id, has_app_id, has_bot_profile))
                and isinstance(event_id, str) and event_id
                and isinstance(recorded_at, (int, float))):
            return None
        return {
            "user": user,
            "role": role,
            "subtype": subtype,
            "cls": cls,
            "has_bot_id": has_bot_id,
            "has_app_id": has_app_id,
            "has_bot_profile": has_bot_profile,
            "event_id": event_id,
            "recorded_at": recorded_at,
        }

    # --- hh-ticket claims (PR-1a) ------------------------------------------
    def ticket_row(self, channel: str, thread_ts: str) -> dict | None:
        """The thread's ticket row, or None when no ticket was claimed yet."""
        with self._lock:
            row = self._db.execute(
                """SELECT channel, thread_ts, repo, cls, state, issue, reason, claimed_at, updated_at, adoption_misses
                   FROM tickets WHERE channel = ? AND thread_ts = ?""",
                (channel, thread_ts),
            ).fetchone()
        if row is None:
            return None
        keys = ("channel", "thread_ts", "repo", "cls", "state", "issue", "reason",
                "claimed_at", "updated_at", "adoption_misses")
        return dict(zip(keys, row))

    def claim_ticket(self, channel: str, thread_ts: str, repo: str, cls: str, *, now: float, worker: bool = True,
                     ack_due: bool = False, trigger_ts: str | None = None) -> str:
        """ONE transaction: claim the thread's ticket slot, with its case, before any gh call.

        trigger_ts: the site complaint the issue is for. The case answers it alone; another complaint
        of the thread that already waits (an earlier claim fell) stays the coordinator's own row.

        Returns the row's state AFTER the claim: "claimed" when this call
        took the claim (no row existed), otherwise the existing state —
        "created" means a dedup refusal, "failed" a terminal one, and
        only "claimed" can proceed to create. "creating"/"uncertain"
        mean a write may have happened, so reconciliation only looks it up.
        Modeled on the enqueue claim: the durable claim precedes every
        external side effect.
        """
        with self._lock:
            self._db.commit()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT state FROM tickets WHERE channel = ? AND thread_ts = ?",
                    (channel, thread_ts),
                ).fetchone()
                if row is not None:
                    self._db.commit()
                    return str(row[0])
                self._db.execute(
                    """INSERT INTO tickets (channel, thread_ts, repo, cls, state, claimed_at, updated_at)
                       VALUES (?, ?, ?, ?, 'claimed', ?, ?)""",
                    (channel, thread_ts, repo, cls, now, now),
                )
                self._db.execute(
                    """INSERT OR IGNORE INTO cases (channel, thread_ts, repo, worker, ack_due, created_at, trigger_ts, later)
                       VALUES (?, ?, ?, ?, ?, ?, ?, EXISTS (
                           SELECT 1 FROM site_complaint_handoffs h
                           JOIN watch_queue q ON q.channel = h.channel AND q.ts = h.trigger_ts
                           WHERE h.channel = ? AND h.thread_ts = ? AND h.trigger_ts != ?
                             AND h.trigger_ts NOT LIKE '%-lead'))""",  # the lead's own note is no complaint
                    (channel, thread_ts, repo, int(worker), int(ack_due), now, trigger_ts,
                     channel, thread_ts, trigger_ts))
                self._db.execute(  # no case answers those: back to the digest at once
                    """UPDATE watch_queue SET sent_at = NULL, sent_kind = NULL, digested_at = NULL, send_attempts = 0
                       WHERE channel = ? AND sent_kind = 'case' AND ts IN (
                           SELECT h.trigger_ts FROM site_complaint_handoffs h
                           WHERE h.channel = ? AND h.thread_ts = ? AND h.trigger_ts != ?)""",
                    (channel, channel, thread_ts, trigger_ts))
                self._db.commit()
                return "claimed"
            except BaseException:
                self._db.rollback()
                raise

    def ticket_creating(self, channel: str, thread_ts: str, *, now: float, again: bool = False) -> bool:
        """claimed -> creating, written BEFORE the gh issue create call (R4-1).
        again: the issue is proven absent on GitHub, uncertain -> creating in the one step."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE tickets SET state = 'creating', updated_at = ?"
                " WHERE channel = ? AND thread_ts = ? AND state = ?",
                (now, channel, thread_ts, "uncertain" if again else "claimed"),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def ticket_uncertain(self, channel: str, thread_ts: str, *, now: float) -> None:
        """The create ran, but its result does not prove what happened."""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE tickets SET state = 'uncertain', updated_at = ?"
                " WHERE channel = ? AND thread_ts = ? AND state IN ('creating', 'uncertain')",
                (now, channel, thread_ts),
            )

    def ticket_adoption_missed(self, channel: str, thread_ts: str, *, now: float) -> None:
        """Keep an attempted ticket eligible for a later adoption pass."""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE tickets SET state = 'uncertain', adoption_misses = adoption_misses + 1, updated_at = ?"
                " WHERE channel = ? AND thread_ts = ? AND state IN ('creating', 'uncertain')",
                (now, channel, thread_ts),
            )

    def ticket_created(self, channel: str, thread_ts: str, issue: int, *, now: float,
                       work: dict | None = None) -> bool:
        """Attach an issue number to an in-progress ticket.

        PR-1b R2 fix 5: when `work` (the pre-computed enqueue decision) is
        given, the ticket's ONE work item is inserted in the SAME transaction
        — a crash between the two writes can no longer leave a created ticket
        without its work item. The dispatcher's sweep still adopts any legacy
        orphan (round-1 rows, a hand-edited db) idempotently.

        An issue already tied to another thread stays with it: False.
        """
        if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
            return False
        with self._lock:
            cursor = self._db.execute(
                "UPDATE tickets SET state = 'created', issue = ?, reason = NULL, updated_at = ?"
                " WHERE channel = ? AND thread_ts = ? AND state IN ('creating', 'uncertain')"
                " AND NOT EXISTS (SELECT 1 FROM tickets t WHERE t.repo = tickets.repo COLLATE NOCASE AND t.issue = ?"
                " AND NOT (t.channel = tickets.channel AND t.thread_ts = tickets.thread_ts))",
                (issue, now, channel, thread_ts, issue),
            )
            if cursor.rowcount == 1 and work is not None \
                    and work.get("state") in ("queued", "refused"):
                self._db.execute(
                    """INSERT OR IGNORE INTO work_items
                       (channel, thread_ts, repo, issue, cls, state, reason, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (channel, thread_ts, work["repo"], issue, work["cls"],
                     work["state"], work.get("reason"), now, now),
                )
            self._db.commit()
            return cursor.rowcount == 1

    def ticket_failed(self, channel: str, thread_ts: str, reason: str, *, now: float,
                      notice_attempts: int = 0) -> bool:
        """Fail the ticket and enqueue its owner notice in the same write."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE tickets SET state = 'failed', reason = ?, updated_at = ?, notice_attempts = ?"
                " WHERE channel = ? AND thread_ts = ? AND state IN ('creating', 'uncertain')",
                (reason, now, notice_attempts, channel, thread_ts),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def pending_ticket_notices(self, limit: int) -> list[tuple[str, str, str]]:
        with self._lock:
            return self._db.execute(
                "SELECT channel, thread_ts, reason FROM tickets"
                " WHERE state = 'failed' AND notice_attempts < ? ORDER BY claimed_at",
                (limit,),
            ).fetchall()

    def claim_ticket_notice(self, channel: str, thread_ts: str, limit: int) -> int | None:
        """Reserve a numbered attempt durably before calling Slack."""
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT notice_attempts FROM tickets"
                " WHERE channel = ? AND thread_ts = ? AND state = 'failed' AND notice_attempts < ?",
                (channel, thread_ts, limit),
            ).fetchone()
            if row is None:
                return None
            attempt = row[0] + 1
            self._db.execute(
                "UPDATE tickets SET notice_attempts = ? WHERE channel = ? AND thread_ts = ?",
                (attempt, channel, thread_ts),
            )
            return attempt

    def ticket_notice_delivered(self, channel: str, thread_ts: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE tickets SET notice_attempts = NULL"
                " WHERE channel = ? AND thread_ts = ? AND state = 'failed'",
                (channel, thread_ts),
            )

    def tickets_in_progress(self) -> list[dict]:
        """Rows claimed but not decided — the restart reconcile worklist (R4-1), tried longest ago first."""
        with self._lock:
            rows = self._db.execute(
                """SELECT channel, thread_ts, repo, cls FROM tickets
                   WHERE state IN ('claimed', 'creating', 'uncertain') ORDER BY updated_at, claimed_at""",
            ).fetchall()
        return [dict(zip(("channel", "thread_ts", "repo", "cls"), row)) for row in rows]

    # --- work items (PR-1b slice 1) ----------------------------------------
    _WORK_ITEM_COLUMNS = ("id", "channel", "thread_ts", "repo", "issue", "cls", "state",
                          "attempts", "branch", "pr", "candidate_sha", "reason",
                          "job", "built_at", "built_sha", "push_attempts", "turn_deadline",
                          "created_at", "updated_at")

    def _work_item_rows(self, where: str, params: tuple) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT {', '.join(self._WORK_ITEM_COLUMNS)} FROM work_items WHERE {where}",
                params,
            ).fetchall()
        return [dict(zip(self._WORK_ITEM_COLUMNS, row)) for row in rows]

    def work_item(self, channel: str, thread_ts: str) -> dict | None:
        """The thread's work item row, or None (one item per ticket, UNIQUE)."""
        rows = self._work_item_rows("channel = ? AND thread_ts = ?", (channel, thread_ts))
        return rows[0] if rows else None

    def work_item_by_id(self, item_id: int) -> dict | None:
        rows = self._work_item_rows("id = ?", (int(item_id),))
        return rows[0] if rows else None

    def enqueue_work_item(self, channel: str, thread_ts: str, repo: str, issue: int,
                          cls: str, *, state: str = "queued", reason: str | None = None,
                          now: float = 0.0) -> str:
        """Idempotently create the ticket's ONE work item (PR-1b enqueue).

        INSERT OR IGNORE on the (channel, thread_ts) UNIQUE key: a repeated
        `created` event (a reconcile adoption racing a request, a redelivered
        turn) changes nothing. Returns the row's state after the call —
        "queued" or "refused" when THIS call inserted it, otherwise the
        existing row's state ("exists"-style answer kept as the stored word).
        """
        if state not in ("queued", "refused"):
            raise ValueError(state)
        with self._lock:
            self._db.execute(
                """INSERT OR IGNORE INTO work_items
                   (channel, thread_ts, repo, issue, cls, state, reason, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (channel, thread_ts, repo, issue, cls, state, reason, now, now),
            )
            row = self._db.execute(
                "SELECT state FROM work_items WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            ).fetchone()
            self._db.commit()
            return str(row[0])

    def next_queued_work_item(self, *, after: tuple[float, int] | None = None) -> dict | None:
        """The oldest queued item after the cursor, only while nothing is working.

        The single `working` slot is global across the bot: while any row is
        working (a live run or a crash leftover the reconcile has not settled
        yet), no queued item is handed out at all. A row marked `built` can
        never be queued again, but the guard stays here too (round 3: `built`
        is final for the turn).
        """
        with self._lock:
            busy = self._db.execute(
                "SELECT 1 FROM work_items WHERE state = 'working' LIMIT 1"
            ).fetchone()
            if busy is not None:
                return None
            row = self._db.execute(
                f"""SELECT {', '.join(self._WORK_ITEM_COLUMNS)} FROM work_items
                    WHERE state = 'queued' AND built_at IS NULL AND (created_at, id) > (?, ?)
                    ORDER BY created_at, id LIMIT 1""",
                after if after is not None else (float("-inf"), 0),
            ).fetchone()
        return dict(zip(self._WORK_ITEM_COLUMNS, row)) if row is not None else None

    def work_runs_stopped(self) -> bool:
        """True when owner/Svetlana paused autonomous work runs (publish included)."""
        with self._lock:
            row = self._db.execute(
                "SELECT work_runs_stopped FROM heartbeat WHERE singleton = 1",
            ).fetchone()
        return bool(row[0]) if row is not None else False

    def set_work_runs_stopped(self, stopped: bool, *, user_id: str, now: float) -> None:
        """Persist the stop valve and append one audit row (who toggled, when)."""
        flag = 1 if stopped else 0
        with self._lock:
            self._db.execute(
                "INSERT INTO heartbeat (singleton, beat_at, work_runs_stopped) VALUES (1, ?, ?)"
                " ON CONFLICT(singleton) DO UPDATE SET work_runs_stopped = excluded.work_runs_stopped",
                (now, flag),
            )
            self._db.execute(
                "INSERT INTO work_runs_control_log (at, user_id, stopped) VALUES (?, ?, ?)",
                (now, user_id, flag),
            )
            self._db.commit()

    def work_runs_control_log_len(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) FROM work_runs_control_log").fetchone()
        return int(row[0])

    def claim_work_run(self, item_id: int, branch: str, *, turn_deadline: float | None = None,
                       now: float, day_start: float | None = None,
                       daily_cap: int | None = None) -> bool:
        """ONE transaction: queued → working (+attempts, branch, deadline) —
        the serialized claim of the bot's single working slot (modeled on
        settle_turn's BEGIN IMMEDIATE). False when another row is working or
        this one is no longer claimable. A claim spends an attempt, even
        when the hand-off cannot be reset. Round 3 (findings 3+4): a row with a `built` marker is REFUSED
        (its turn is final — only publish may touch it), no job label is
        written (the run identity is the dedicated worker uid), and the claim
        persists `turn_deadline` — the last moment this row may hold the slot
        before the reconcile kills the worker and settles it.

        Slice 4: with daily_cap and day_start the claim is ALSO the atomic
        daily-budget check — this day's claims (work_claims rows at
        >= day_start) are counted in the same transaction, and at/over the
        cap the claim refuses: the item stays queued, no attempt spent.
        Every successful claim appends one work_claims row, so the counter
        counts actual launches, retries included."""
        with self._lock:
            self._db.commit()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                stopped = self._db.execute(
                    "SELECT work_runs_stopped FROM heartbeat WHERE singleton = 1",
                ).fetchone()
                if stopped is not None and stopped[0]:
                    self._db.commit()
                    return False
                busy = self._db.execute(
                    "SELECT 1 FROM work_items WHERE state = 'working' AND id != ?", (int(item_id),)
                ).fetchone()
                if busy is not None:
                    self._db.commit()
                    return False
                if daily_cap is not None and day_start is not None:
                    claimed = self._db.execute(
                        "SELECT COUNT(*) FROM work_claims WHERE at >= ?", (float(day_start),)
                    ).fetchone()
                    if int(claimed[0]) >= int(daily_cap):
                        self._db.commit()
                        return False
                cursor = self._db.execute(
                    """UPDATE work_items SET state = 'working', branch = ?,
                       attempts = attempts + 1, job = NULL, reason = NULL,
                       turn_deadline = ?, updated_at = ?
                       WHERE id = ? AND state = 'queued' AND built_at IS NULL""",
                    (branch, turn_deadline, now, int(item_id)),
                )
                if cursor.rowcount != 1:
                    self._db.commit()
                    return False
                self._db.execute(
                    "INSERT INTO work_claims (at, item_id) VALUES (?, ?)",
                    (now, int(item_id)),
                )
                self._db.commit()
                return True
            except BaseException:
                self._db.rollback()
                raise

    def mark_work_built(self, item_id: int, *, sha: str, now: float) -> bool:
        """working → built, PERSISTING the validated tip as `built_sha` (R4
        fix 7).

        Written only after the quarantined import accepted out/work.bundle;
        after it, only the idempotent push/PR publish path may run — pushing
        EXACTLY built_sha, never re-reading out/ — and never the turn again.
        Legacy built rows without a SHA are never imported again."""
        if not isinstance(sha, str) or len(sha) not in (40, 64) \
                or not all(c in "0123456789abcdef" for c in sha):
            return False
        with self._lock:
            cursor = self._db.execute(
                "UPDATE work_items SET built_at = ?, built_sha = ?, updated_at = ?"
                " WHERE id = ? AND state = 'working' AND built_at IS NULL",
                (now, sha, now, int(item_id)),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def note_publish_attempt(self, item_id: int, *, now: float) -> int:
        """Count one deferred push/PR publish pass; returns the new counter."""
        with self._lock:
            self._db.execute(
                "UPDATE work_items SET push_attempts = push_attempts + 1, updated_at = ?"
                " WHERE id = ? AND state = 'working'",
                (now, int(item_id)),
            )
            self._db.commit()
            row = self._db.execute(
                "SELECT push_attempts FROM work_items WHERE id = ?", (int(item_id),)
            ).fetchone()
            return int(row[0]) if row is not None else 0

    # --- cases (the way back to the staff thread) ---------------------------
    _CASE_COLUMNS = ("channel", "thread_ts", "repo", "issue", "state", "worker", "ack_due", "later", "sending", "spent",
                     "answered_at", "created_at", "tried_at", "seen_at", "raised_at", "raised_why",
                     "closed_at", "trigger_ts")

    def case(self, channel: str, thread_ts: str) -> dict | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {', '.join(self._CASE_COLUMNS)} FROM cases"
                " WHERE channel = ? AND thread_ts = ?", (channel, thread_ts)).fetchone()
        return dict(zip(self._CASE_COLUMNS, row)) if row is not None else None

    def case_set(self, channel: str, thread_ts: str, **values) -> None:
        if not values or not set(values) <= set(self._CASE_COLUMNS[2:]):
            raise ValueError("case columns")
        with self._lock, self._db:
            self._db.execute(
                f"UPDATE cases SET {', '.join(f'{name} = ?' for name in values)}"
                " WHERE channel = ? AND thread_ts = ?", (*values.values(), channel, thread_ts))

    def open_case_keys(self) -> list[tuple[str, str]]:
        """The case tried longest ago first: a failed read must not keep its place in front."""
        with self._lock:
            return self._db.execute(
                "SELECT channel, thread_ts FROM cases WHERE state = 'open'"
                " ORDER BY COALESCE(tried_at, 0), created_at, thread_ts"
            ).fetchall()

    def open_case_words(self) -> list[tuple[dict, list[str]]]:
        """Each case with the staff words the coordinator has not been told about, oldest first.
        A word survives a failed raise and the closing of its case."""
        with self._lock:
            rows = self._db.execute("SELECT channel, thread_ts, ts FROM case_words WHERE raised = 0"
                                    " ORDER BY ts").fetchall()
        words: dict[tuple[str, str], list[str]] = {}
        for channel, thread_ts, ts in rows:
            words.setdefault((channel, thread_ts), []).append(ts)
        return [(case, found) for key, found in words.items() if (case := self.case(*key)) is not None]

    def settle_case_words(self, channel: str, words: list[str]) -> None:
        """The coordinator was told about these very words; any other one waits for its own raise."""
        with self._lock:
            self._db.executemany("UPDATE case_words SET raised = 1 WHERE channel = ? AND ts = ?",
                                 [(channel, ts) for ts in words])
            self._db.execute("DELETE FROM case_words WHERE raised = 1 AND ack != 'due'")
            self._db.commit()

    def case_word_acks_due(self) -> list[tuple[str, str, str, float]]:
        """(channel, thread, word, received), the one tried longest ago first."""
        with self._lock:
            return self._db.execute("SELECT channel, thread_ts, ts, received_at FROM case_words"
                                    " WHERE ack = 'due' ORDER BY ack_tried_at, ts").fetchall()

    def case_word_ack(self, channel: str, ts: str, *, done: bool, now: float) -> None:
        with self._lock:
            self._db.execute("UPDATE case_words SET ack = ?, ack_tried_at = ? WHERE channel = ? AND ts = ?"
                             " AND ack = 'due'", ("done" if done else "due", now, channel, ts))
            self._db.execute("DELETE FROM case_words WHERE raised = 1 AND ack != 'due'")
            self._db.commit()

    # ACK and digest delivery are independent of whether staff received a verified answer.
    # Share eligibility across polling, reminders and explicit follow-up receipts.
    _SITE_FOLLOWUP = """
        q.state = 'open' AND q.route = 'owner'
        AND q.ts GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]'
        AND NOT EXISTS (SELECT 1 FROM watch_route r WHERE r.channel = q.channel
                        AND r.ts = q.ts AND r.status = 'waiting_owner')
    """

    def has_site_followup(self, channel: str, thread: str) -> bool:
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM site_complaint_handoffs h JOIN watch_queue q"
                " ON q.channel = h.channel AND q.ts = h.trigger_ts"
                f" WHERE h.channel = ? AND h.thread_ts = ? AND {self._SITE_FOLLOWUP} LIMIT 1",
                (channel, thread)).fetchone() is not None

    def answered_case_keys(self, *, watch_s: float, tried_before: float) -> list[tuple[str, str]]:
        """Cases to look at once more: a person may have reopened the issue. A case leaves only after
        an issue was read past its last watched moment, so no reopening before it is missed."""
        with self._lock:
            return self._db.execute(
                "SELECT channel, thread_ts FROM cases WHERE state = 'closed' AND (COALESCE(seen_at, 0) <= closed_at + ?"
                " OR EXISTS (SELECT 1 FROM site_complaint_handoffs h JOIN watch_queue q"
                " ON q.channel = h.channel AND q.ts = h.trigger_ts WHERE h.channel = cases.channel"
                f" AND h.thread_ts = cases.thread_ts AND {self._SITE_FOLLOWUP}))"
                " AND COALESCE(tried_at, 0) <= ? ORDER BY COALESCE(tried_at, 0), thread_ts",
                (watch_s, tried_before)).fetchall()

    # The only way a ticket older than the cases table gets its case: (worker, fallback time).
    _OLD_TICKET_CASES = """INSERT OR IGNORE INTO cases (channel, thread_ts, repo, issue, worker, created_at, later)
        SELECT t.channel, t.thread_ts, t.repo, t.issue, ?, COALESCE(t.claimed_at, ?), EXISTS (
            SELECT 1 FROM site_complaint_handoffs h
            JOIN watch_queue q ON q.channel = h.channel AND q.ts = h.trigger_ts
            WHERE h.channel = t.channel AND h.thread_ts = t.thread_ts AND q.created_at > t.claimed_at)
        FROM tickets t"""

    def sync_cases(self, *, now: float) -> None:
        """Tickets older than this table get their case, and a case knows its ticket's issue."""
        with self._lock, self._db:
            self._db.execute(
                self._OLD_TICKET_CASES, (1, now))
            self._db.execute(
                "UPDATE cases SET issue = (SELECT t.issue FROM tickets t WHERE t.channel = cases.channel"
                " AND t.thread_ts = cases.thread_ts) WHERE issue IS NULL")

    def site_rows_without_ticket(self, channel: str, *, before: float) -> list[dict]:
        """Open site handoffs of threads with no ticket yet.
        The handoff names the thread; a row without one is never guessed about."""
        with self._lock:
            rows = self._db.execute(
                """SELECT q.channel, h.thread_ts, q.ts, q.created_at FROM watch_queue q
                   JOIN site_complaint_handoffs h ON h.channel = q.channel AND h.trigger_ts = q.ts
                   LEFT JOIN tickets t ON t.channel = q.channel AND t.thread_ts = h.thread_ts
                   WHERE q.state = 'open' AND q.channel = ? AND q.created_at < ? AND q.ts NOT LIKE '%-%'
                     AND NOT EXISTS (SELECT 1 FROM watch_route r WHERE r.channel = q.channel AND r.ts = q.ts)
                     AND t.channel IS NULL
                   ORDER BY q.created_at, q.ts""", (channel, before)).fetchall()
        return [dict(zip(("channel", "thread_ts", "ts", "created_at"), row)) for row in rows]

    def release_carried_rows(self, *, untaken_before: float | None = None) -> None:
        """Rows carried by a case go back to the coordinator digest: those that still have no case,
        or (None) all of them, when `[cases]` is off and nobody follows a case."""
        with self._lock, self._db:
            self._db.execute(
                """UPDATE watch_queue SET sent_at = NULL, sent_kind = NULL, digested_at = NULL, send_attempts = 0
                   WHERE state = 'open' AND sent_kind = 'case' AND (? IS NULL OR created_at < ? AND NOT EXISTS (
                     SELECT 1 FROM site_complaint_handoffs h
                     JOIN cases c ON c.channel = h.channel AND c.thread_ts = h.thread_ts
                     WHERE h.channel = watch_queue.channel AND h.trigger_ts = watch_queue.ts
                       AND (c.trigger_ts IS NULL OR c.trigger_ts = watch_queue.ts)))""",
                (untaken_before, untaken_before))

    def cover_site_followup(self, channel: str, thread: str, trigger: str, *, at: float) -> bool:
        """Settle only the explicitly confirmed staff message in this answered thread."""
        with self._lock, self._db:
            return self._db.execute(
                f"""UPDATE watch_queue AS q SET state = 'closed'
                    WHERE q.channel = ? AND q.ts = ? AND q.created_at < ? AND {self._SITE_FOLLOWUP}
                      AND NOT EXISTS (SELECT 1 FROM site_complaint_handoffs h WHERE h.channel = q.channel
                                      AND h.trigger_ts = q.ts AND h.thread_ts != ?)
                      AND EXISTS (SELECT 1 FROM site_complaint_handoffs h JOIN cases c
                                  ON c.channel = h.channel AND c.thread_ts = h.thread_ts
                                  WHERE h.channel = q.channel AND h.trigger_ts = q.ts
                                  AND h.thread_ts = ? AND c.state = 'closed'
                                  AND c.answered_at < ? AND c.sending IS NULL)""",
                (channel, trigger, at, thread, thread, at)).rowcount == 1

    def stale_site_followups(self, *, before: float) -> list[tuple[str, str, str]]:
        """Oldest unresolved staff message per answered thread, even after GitHub polling ends."""
        with self._lock:
            return self._db.execute(
                f"""SELECT c.channel, c.thread_ts, MIN(q.ts)
                   FROM cases c JOIN site_complaint_handoffs h
                     ON h.channel = c.channel AND h.thread_ts = c.thread_ts
                   JOIN watch_queue q ON q.channel = h.channel AND q.ts = h.trigger_ts
                   WHERE c.state = 'closed' AND c.issue IS NOT NULL AND c.closed_at <= ?
                     AND q.created_at <= ? AND {self._SITE_FOLLOWUP}
                   GROUP BY c.channel, c.thread_ts ORDER BY MIN(q.created_at), c.channel, c.thread_ts""",
                (before, before)).fetchall()

    def close_settled_watch_rows(self) -> None:
        """A closed case ends the rows of its thread that came before its issue (one the watch routes itself:
        once reported) and its reported work results (`<thread_ts>-<event>`); a later message of the thread and
        any row the issue was not filed for stay with the coordinator;
        a watch question waits for its own answer and ends when it is resolved and reported."""
        with self._lock, self._db:
            self._db.execute(
                """UPDATE watch_queue SET state = 'closed' WHERE state = 'open' AND (
                     (sent_at IS NOT NULL AND EXISTS (
                        SELECT 1 FROM watch_route r WHERE r.channel = watch_queue.channel
                        AND r.ts = watch_queue.ts AND r.status = 'resolved'))
                     OR EXISTS (
                        SELECT 1 FROM cases c WHERE c.channel = watch_queue.channel AND c.state = 'closed'
                        AND NOT EXISTS (
                               SELECT 1 FROM watch_route r WHERE r.channel = watch_queue.channel
                               AND r.ts = watch_queue.ts AND r.status = 'waiting_owner')
                        AND ((watch_queue.sent_at IS NOT NULL
                              AND substr(watch_queue.ts, 1, length(c.thread_ts) + 1) = c.thread_ts || '-')
                             OR (watch_queue.ts NOT LIKE '%-lead' AND watch_queue.created_at <= c.created_at
                                 AND (c.trigger_ts IS NULL OR c.trigger_ts = watch_queue.ts)
                                 AND (watch_queue.sent_at IS NOT NULL OR NOT EXISTS (
                                     SELECT 1 FROM watch_route r WHERE r.channel = watch_queue.channel
                                     AND r.ts = watch_queue.ts))
                                 AND (c.thread_ts = watch_queue.ts
                                 OR EXISTS (SELECT 1 FROM site_complaint_handoffs h WHERE h.channel = c.channel
                                            AND h.thread_ts = c.thread_ts AND h.trigger_ts = watch_queue.ts))))))""")

    def issue_of_another_thread(self, repo: str, issue: int, channel: str, thread_ts: str) -> bool:
        """GitHub does not tell letter case in a repository name, so neither does this."""
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM tickets WHERE repo = ? COLLATE NOCASE AND issue = ? AND NOT (channel = ? AND thread_ts = ?)",
                (repo, issue, channel, thread_ts)).fetchone() is not None

    def forget_adoption_misses(self) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE tickets SET adoption_misses = 0 WHERE state IN ('creating', 'uncertain')")

    def revive_uncertain_tickets(self) -> None:
        """Tickets given up as `uncertain-not-found` before re-creation existed or without it:
        backlog, so their case starts without a worker."""
        with self._lock, self._db:
            self._db.execute(  # a ticket lost while `[cases]` was off already has its row
                "UPDATE cases SET worker = 0 WHERE EXISTS (SELECT 1 FROM tickets t WHERE t.channel = cases.channel"
                " AND t.thread_ts = cases.thread_ts AND t.state = 'failed' AND t.reason = 'uncertain-not-found')")
            self._db.execute(
                self._OLD_TICKET_CASES + " WHERE t.state = 'failed' AND t.reason = 'uncertain-not-found'", (0, 0))
            self._db.execute(
                "UPDATE tickets SET state = 'uncertain', reason = NULL, adoption_misses = 0, notice_attempts = NULL"
                " WHERE state = 'failed' AND reason = 'uncertain-not-found'")

    def created_tickets_without_work_items(self) -> list[dict]:
        """Created tickets with no work item row — the orphan sweep worklist
        (R2 fix 5): every dispatcher tick adopts each of them exactly once."""
        with self._lock:
            rows = self._db.execute(
                """SELECT t.channel, t.thread_ts, t.repo, t.cls, t.issue FROM tickets t
                   LEFT JOIN work_items w ON w.channel = t.channel AND w.thread_ts = t.thread_ts
                   WHERE t.state = 'created' AND t.issue IS NOT NULL AND w.channel IS NULL
                   ORDER BY t.claimed_at""",
            ).fetchall()
        keys = ("channel", "thread_ts", "repo", "cls", "issue")
        return [dict(zip(keys, row)) for row in rows]

    def working_work_items(self) -> list[dict]:
        """Rows left in `working` — the restart reconcile worklist (crash leftovers)."""
        return self._work_item_rows("state = 'working' ORDER BY created_at, id", ())

    def propose_work_item(self, item_id: int, *, pr: int, candidate_sha: str,
                          now: float, reset_breaker_key: str | None = None) -> bool:
        """working → proposed with the PR number and its head SHA, once."""
        if not isinstance(pr, int) or isinstance(pr, bool) or pr <= 0:
            return False
        with self._lock:
            try:
                cursor = self._db.execute(
                    """UPDATE work_items SET state = 'proposed', pr = ?, candidate_sha = ?,
                       reason = NULL, updated_at = ? WHERE id = ? AND state = 'working'""",
                    (pr, candidate_sha, now, int(item_id)),
                )
                if cursor.rowcount == 1 and reset_breaker_key:
                    self._db.execute(
                        "INSERT INTO watch_meta (key, value) VALUES (?, 0.0)"
                        " ON CONFLICT(key) DO UPDATE SET value = 0.0",
                        (reset_breaker_key,),
                    )
                self._db.commit()
                return cursor.rowcount == 1
            except BaseException:
                self._db.rollback()
                raise

    def requeue_work_item(self, item_id: int, *, reason: str, now: float) -> bool:
        """working → queued for the one bounded retry; the attempt stays counted.

        Round 3 finding 4: a row with a `built` marker is NEVER requeued —
        its turn is final, only the publish steps may retry."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE work_items SET state = 'queued', reason = ?, updated_at = ?"
                " WHERE id = ? AND state = 'working' AND built_at IS NULL",
                (reason, now, int(item_id)),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def fail_work_item(self, item_id: int, *, reason: str, now: float,
                       breaker_key: str | None = None, breaker_trip_n: int = 0,
                       breaker_actor: str = "") -> bool:
        """working → failed (terminal for this slice; the owner message follows).

        When `breaker_key` is given (slice 4, review 2), the consecutive
        system-failure streak increment and the automatic stop-valve trip
        commit in the SAME transaction — a locked `watch_meta` rolls back the
        failure too instead of losing the breaker event.
        """
        with self._lock:
            try:
                cursor = self._db.execute(
                    "UPDATE work_items SET state = 'failed', reason = ?, updated_at = ?"
                    " WHERE id = ? AND state = 'working'",
                    (reason, now, int(item_id)),
                )
                if cursor.rowcount == 1 and breaker_key and breaker_trip_n > 0:
                    meta = self._db.execute(
                        "SELECT value FROM watch_meta WHERE key = ?", (breaker_key,)
                    ).fetchone()
                    streak = float(meta[0] if meta is not None else 0.0) + 1.0
                    self._db.execute(
                        "INSERT INTO watch_meta (key, value) VALUES (?, ?)"
                        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (breaker_key, streak),
                    )
                    if streak >= breaker_trip_n:
                        self._db.execute(
                            "INSERT INTO heartbeat (singleton, beat_at, work_runs_stopped)"
                            " VALUES (1, ?, 1) ON CONFLICT(singleton) DO UPDATE"
                            " SET work_runs_stopped = 1",
                            (now,),
                        )
                        self._db.execute(
                            "INSERT INTO work_runs_control_log (at, user_id, stopped) VALUES (?, ?, 1)",
                            (now, breaker_actor),
                        )
                self._db.commit()
                return cursor.rowcount == 1
            except BaseException:
                self._db.rollback()
                raise

    def no_change_work_item(self, item_id: int, *, reason: str, now: float) -> bool:
        """working → no-change (slice 2, terminal): the turn ended with a valid
        verdict — nothing is pushed, no PR, no staff thread post; `reason` is
        the verdict's enum word and persists for the owner digest line."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE work_items SET state = 'no-change', reason = ?, updated_at = ?"
                " WHERE id = ? AND state = 'working'",
                (reason, now, int(item_id)),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def cancel_work_item(self, item_id: int, *, reason: str, now: float) -> bool:
        """queued|working → cancelled (slice 2, terminal): the issue closed
        before launch or publication — no run, no push, no PR."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE work_items SET state = 'cancelled', reason = ?, updated_at = ?"
                " WHERE id = ? AND state IN ('queued', 'working')",
                (reason, now, int(item_id)),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def refuse_work_item(self, item_id: int, *, reason: str, now: float) -> bool:
        """queued|working → refused: the provenance gate failed (re)checking."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE work_items SET state = 'refused', reason = ?, updated_at = ?"
                " WHERE id = ? AND state IN ('queued', 'working')",
                (reason, now, int(item_id)),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def requeue_terminal_work_item(self, item_id: int, *, now: float) -> str:
        """Slice 4 (`ход заново`): no-change/cancelled/failed/refused → queued
        with the FULL attempt/built reset (attempts, branch, pr,
        candidate_sha, built_at, built_sha, push_attempts, turn_deadline),
        exactly once. Returns "queued", or "state" when the row is not in
        one of the four terminal states (a queued/working/proposed row and
        a missing id both refuse — the guarded UPDATE decides)."""
        with self._lock:
            cursor = self._db.execute(
                """UPDATE work_items SET state = 'queued', attempts = 0, branch = NULL,
                   pr = NULL, candidate_sha = NULL, reason = NULL, job = NULL,
                   built_at = NULL, built_sha = NULL, push_attempts = 0,
                   turn_deadline = NULL, updated_at = ?
                   WHERE id = ? AND state IN ('no-change', 'cancelled', 'failed', 'refused')""",
                (now, int(item_id)),
            )
            self._db.commit()
            return "queued" if cursor.rowcount == 1 else "state"

    def note_work_reason(self, item_id: int, reason: str, *, now: float) -> None:
        """Record why a QUEUED item is not starting (isolation outage) — it keeps its place."""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE work_items SET reason = ?, updated_at = ? WHERE id = ? AND state = 'queued'",
                (reason, now, int(item_id)),
            )

    # --- lead: one durable conversation per Slack thread ------------------
    def _lead_rows(self, where, params):
        cursor = self._db.execute("SELECT * FROM lead_runs WHERE " + where, params)
        keys = [column[0] for column in cursor.description]
        return [dict(zip(keys, row)) for row in cursor]

    def lead_run(self, channel, thread_ts):
        with self._lock:
            rows = self._lead_rows("channel = ? AND thread_ts = ?", (channel, thread_ts))
            return rows[0] if rows else None

    def lead_queue(self, channels):
        if not channels:
            return []
        marks = ",".join("?" for _ in channels)
        with self._lock:
            return self._lead_rows(
                f"channel IN ({marks}) AND (state IN ('queued', 'working') OR external_action IS NOT NULL)"
                " ORDER BY state != 'working', updated_at, id", tuple(channels),
            )

    def lead_waiting(self, channels, *, before):
        """Questions asked before `before` and not answered yet."""
        marks = ",".join("?" for _ in channels)
        with self._lock:
            return self._lead_rows(
                f"channel IN ({marks}) AND state IN ('waiting_staff', 'waiting_svetlana')"
                " AND external_action IS NULL AND updated_at < ? ORDER BY updated_at, id", (*channels, before))

    def _migrate_lead_runs(self):
        self._db.execute(LEAD_RUNS_SCHEMA)
        (schema,) = self._db.execute("SELECT sql FROM sqlite_master WHERE name = 'lead_runs'").fetchone()
        if "'handed_off'" not in schema:
            self._db.execute("ALTER TABLE lead_runs RENAME TO lead_runs_old")
            self._db.execute(LEAD_RUNS_SCHEMA)
            self._db.execute("INSERT INTO lead_runs SELECT * FROM lead_runs_old")
            self._db.execute("DROP TABLE lead_runs_old")

    def _lead_admit(self, channel, thread_ts, ts, author, message_ts, risk, now):
        if ts == thread_ts and self._db.execute(
                "INSERT OR IGNORE INTO lead_runs"
                " (channel, thread_ts, author, risk, state, session_id, created_at, updated_at, latest_human_ts)"
                " SELECT ?, ?, ?, ?, 'queued', ?, ?, ?, ? WHERE NOT EXISTS"
                " (SELECT 1 FROM tickets WHERE channel = ? AND thread_ts = ?)",
                (channel, thread_ts, author, risk, str(uuid.uuid4()), now, now, message_ts, channel, thread_ts),
        ).rowcount:
            return "lead-created"
        # A request added after the coordinator closed the first one: a new round with its own markers.
        if self._db.execute(
                "UPDATE lead_runs SET state = 'queued', session_id = ?, session_attempted = 0, steps = 0,"
                " failures = 0, deadline = NULL,"
                " site_status = CASE site_status WHEN 'unknown' THEN 'unknown' ELSE 'not_applied' END, reason = 'reopened',"
                " result = '{\"outcome\": \"reopened\", \"dialog\": \"answered\"}', author = ?, updated_at = ?,"
                " latest_human_ts = ?, risk = MIN(risk, ?)"
                " WHERE channel = ? AND thread_ts = ? AND state = 'handed_off' AND external_action IS NULL"
                " AND ? > MAX(latest_human_ts, last_human_ts) AND EXISTS (SELECT 1 FROM cases c WHERE c.channel = lead_runs.channel"
                " AND c.thread_ts = lead_runs.thread_ts AND c.state = 'closed')",
                (str(uuid.uuid4()), author, now, message_ts, risk, channel, thread_ts, message_ts),
        ).rowcount:
            return "lead-created"
        # A late event of a word the lead has read already belongs to its handoff: nobody answers it again.
        if self._db.execute(
                "UPDATE lead_runs SET latest_human_ts = MAX(latest_human_ts, ?), risk = MIN(risk, ?),"
                " state = CASE WHEN state IN ('waiting_staff', 'waiting_svetlana', 'done')"
                " AND ? > last_human_ts THEN 'queued' ELSE state END"
                " WHERE channel = ? AND thread_ts = ? AND (state != 'handed_off' OR ? <= last_human_ts)",
                (message_ts, risk, message_ts, channel, thread_ts, message_ts),
        ).rowcount:
            return "lead-touched"
        return None

    @staticmethod
    def _lead_ts(observed):
        seconds, fraction = divmod(observed, 1_000_000)
        return f"{seconds}.{fraction:06d}"

    def lead_pending(self, channel, thread_ts, observed, passed=()):
        """An unseen reply is still being decided; it has not advanced the lead watermark.
        `passed`: words the lead has seen in the thread and knows to start nothing."""
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM inbox WHERE channel = ? AND thread_ts = ? AND ts > ?"
                " AND ts NOT IN (SELECT value FROM json_each(?)) LIMIT 1",
                (channel, thread_ts, self._lead_ts(observed), json.dumps(list(passed))),
            ).fetchone() is not None

    def lead_release(self, run_id, *, now, intent):
        """Once the case (or digest fallback) owns the request, retire any adopted queued work."""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE work_items SET state = 'refused', reason = 'lead-handoff', updated_at = ?"
                " WHERE (channel, thread_ts) = (SELECT channel, thread_ts FROM lead_runs WHERE id = ?)"
                " AND state = 'queued'",
                (now, run_id),
            )
            self._db.execute(
                "UPDATE lead_runs SET state = 'handed_off', updated_at = ?, deadline = NULL,"
                " external_action = ? WHERE id = ?",
                (now, intent, run_id),
            )

    def lead_adopt_tickets(self, channels, classes, *, now):
        """Take over only unstarted, unassigned work with human provenance."""
        marks = ",".join("?" for _ in channels)
        with self._lock, self._db:
            rows = self._db.execute(
                f"""SELECT t.channel, t.thread_ts, p.user, t.cls FROM tickets t
                    JOIN threads th USING (channel, thread_ts)
                    JOIN admission_provenance p ON p.channel = th.channel AND p.ts = th.trigger_ts
                    JOIN cases c USING (channel, thread_ts)
                    LEFT JOIN work_items w USING (channel, thread_ts)
                    LEFT JOIN lead_runs l USING (channel, thread_ts)
                    WHERE t.channel IN ({marks}) AND t.state = 'created' AND l.id IS NULL
                      AND c.worker = 1 AND c.state = 'open' AND c.sending IS NULL AND c.answered_at IS NULL
                      AND NOT (p.has_bot_id OR p.has_app_id OR p.has_bot_profile)
                      AND (w.id IS NULL OR (w.state = 'queued' AND w.attempts = 0))""", tuple(channels),
            ).fetchall()
            self._db.executemany(
                "INSERT OR IGNORE INTO lead_runs (channel, thread_ts, author, risk, state, session_id,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)",
                [(channel, thread, author, classes.index(cls), str(uuid.uuid4()), now, now)
                 for channel, thread, author, cls in rows if cls in classes and author],
            )

    def lead_claim(self, run_id, *, now, deadline, day_start, cap, channels):
        """Charge before launch. Return 'cap' for the day limit, False for a busy slot."""
        key = f"lead:steps:{int(day_start)}"
        marks = ",".join("?" for _ in channels)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            spent = self._db.execute("SELECT value FROM watch_meta WHERE key = ?", (key,)).fetchone()
            if cap == 0 or (spent and spent[0] >= cap):
                return "cap"
            if not self._db.execute(
                "UPDATE lead_runs SET state = 'working', steps = steps + 1, deadline = ?, updated_at = ?"
                " WHERE id = ? AND state = 'queued' AND NOT EXISTS"
                f" (SELECT 1 FROM lead_runs WHERE state = 'working' AND channel IN ({marks}))",
                (deadline, now, run_id, *channels),
            ).rowcount:
                return False
            self._db.execute(
                "INSERT INTO watch_meta (key, value) VALUES (?, 1)"
                " ON CONFLICT(key) DO UPDATE SET value = value + 1", (key,),
            )
            return True

    def lead_set(self, run_id, *, now, observed=None, passed=(), min_risk=None, **values):
        """Dispatcher-owned fields. An effect requires no newer admitted or undecided reply."""
        if values.keys() - {"state", "last_human_ts", "risk", "deadline", "external_action", "reason",
                            "failures", "result", "site_status", "session_attempted"}:
            raise ValueError("unsupported lead field")
        assignments = ["updated_at = ?"]
        params = [now]
        for name, value in values.items():
            if name == "state" and value in ("done", "waiting_staff", "waiting_svetlana"):
                assignments.append("state = CASE WHEN latest_human_ts > last_human_ts THEN 'queued' ELSE ? END")
            elif name == "risk":
                assignments.append("risk = MIN(risk, ?)")
            else:
                assignments.append(f"{name} = ?")
            params.append(value)
        where = "id = ?"
        params.append(run_id)
        if observed is not None:
            where += (" AND latest_human_ts <= ? AND NOT EXISTS (SELECT 1 FROM inbox i"
                      " WHERE i.channel = lead_runs.channel AND i.thread_ts = lead_runs.thread_ts AND i.ts > ?"
                      " AND i.ts NOT IN (SELECT value FROM json_each(?)))")
            params.extend((observed, self._lead_ts(observed), json.dumps(list(passed))))
        if min_risk is not None:
            where += " AND risk >= ?"
            params.append(min_risk)
        with self._lock, self._db:
            return bool(self._db.execute(
                f"UPDATE lead_runs SET {', '.join(assignments)} WHERE {where}", params,
            ).rowcount)

    # --- inbox: the durable intake (r7-A) ---------------------------------
    def inbox_put(self, event_key: str, event: dict, *, now: float | None = None,
                  kind: str = "plain") -> bool:
        """ONE local transaction: the envelope lands in the inbox. No Slack calls.

        This is the whole pre-ack handling: INSERT OR IGNORE, so a duplicate
        envelope (the event_key PRIMARY KEY) or another copy of the same
        message AND kind (the unique (channel, ts, kind) index — r8: the
        plain and the mention copy of one message are two rows, a second
        copy of the same kind is not) changes nothing and is simply reported
        as already filed. True when the row is new. An exception propagates:
        the caller then does not ack, and Slack redelivers.

        The statement runs with a busy timeout of at most one second (r8):
        it is the whole pre-ack work of a Socket Mode envelope (3 s budget),
        so a locked db fails fast instead of holding the ack for the 5 s
        connection default — the error propagates, the envelope is not
        acked, Slack redelivers and the catch-up pass covers the channels.
        """
        received_at = time.time() if now is None else now
        if not self._inbox_lock.acquire(timeout=1):
            raise sqlite3.OperationalError("inbox writer busy")
        try:
            cursor = self._inbox_db.execute(
                "INSERT OR IGNORE INTO inbox"
                " (event_key, channel, ts, kind, thread_ts, user, payload_json, received_at)"
                " SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS"
                " (SELECT 1 FROM failed_requests WHERE event_id = ?)",
                (event_key, event.get("channel") or "", event.get("ts") or "", kind,
                 event.get("thread_ts"), event.get("user"),
                 json.dumps(event, ensure_ascii=False), received_at, event_key),
            )
            return cursor.rowcount == 1
        finally:
            self._inbox_lock.release()

    def inbox_next(self) -> tuple[str, dict, int] | None:
        """The oldest inbox row: (event_key, event payload, attempts so far).

        Arrival order, not processing order: received_at first, the insertion
        rowid as the tiebreaker inside one clock tick. The row is NOT removed
        here — only the outcome transactions below delete it, so a crash
        between taking and deciding leaves the request in place for the
        restart (the admission itself stays side-effect free until then).
        """
        with self._lock:
            row = self._db.execute(
                "SELECT event_key, payload_json, attempts FROM inbox"
                " ORDER BY received_at, rowid LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return str(row[0]), json.loads(row[1]), int(row[2])

    def inbox_count(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) FROM inbox").fetchone()
        return int(row[0])

    def inbox_pending(self, channel: str, ts: str) -> bool:
        """True while some inbox row for this exact message is still undecided (r8).

        Kind-independent on purpose (a conservative superset): the caller
        needs to know whether the message owes a decision at all, whichever
        copy filed it.
        """
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM inbox WHERE channel = ? AND ts = ?", (channel, ts)
            ).fetchone()
        return row is not None

    def finish_inbox(self, event_key: str) -> None:
        """Drop the inbox row of a decided-but-not-queued message.

        For ignored / not-model / duplicate outcomes nothing else is written:
        a later copy of the same message that does reach the model (the plain
        copy before the mention) must still be able to queue it.
        """
        with self._lock:
            try:
                self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                self._db.commit()
            except BaseException:
                # A commit that lost its busy race must not leave the
                # deletion open on the shared connection (review r8.4): the
                # retry path would otherwise see its own uncommitted work.
                with contextlib.suppress(Exception):
                    self._db.rollback()
                raise

    def handoff_deliveries(self, event_key: str) -> set[str]:
        with self._lock:
            row = self._db.execute("SELECT handoff_sent FROM inbox WHERE event_key = ?", (event_key,)).fetchone()
        return set(json.loads(row[0])) if row else set()

    def record_handoff_deliveries(self, event_key: str, delivered: set[str]) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE inbox SET handoff_sent = ? WHERE event_key = ?",
                             (json.dumps(sorted(delivered)), event_key))

    def claim_and_finish_inbox(self, event_key: str, channel: str, ts: str, *, now: str = "") -> str | None:
        """ONE transaction: both claims and the inbox delete (a service command handled).

        The reply itself is posted AFTER this transaction, best effort: the
        decision is durable the moment the row goes, so a crash before the
        post costs one unanswered (but claimed, hence not re-answered)
        service command. Returns "event" or "message" when a claim already
        existed — the row is still deleted, the caller answers "duplicate"
        and posts nothing.
        """
        with self._lock:
            try:
                event_new = self._db.execute(
                    "INSERT OR IGNORE INTO events (event_id, seen_at) VALUES (?, ?)", (event_key, now)
                ).rowcount == 1
                if not event_new:
                    self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                    self._db.commit()
                    return "event"
                message_new = self._db.execute(
                    "INSERT OR IGNORE INTO messages (channel, ts, seen_at) VALUES (?, ?, ?)", (channel, ts, now)
                ).rowcount == 1
                self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                self._db.commit()
                if not message_new:
                    return "message"
                return None
            except BaseException:
                # BaseException, not Exception: a real process stop
                # (SystemExit/KeyboardInterrupt) rolls the whole decision back.
                self._db.rollback()
                raise

    def claim_case_word(self, event_key: str, channel: str, ts: str, thread_ts: str, *, seen_at: str = "",
                        now: float) -> str:
        """ONE transaction: the event claim, the channel+ts claim, the word's own row
        and the inbox delete — a staff word of a thread handed off while its case is
        open becomes durable the moment its inbox row goes (r7-A): after a crash the
        case loop raises it, a crash before it leaves the inbox row for the restart.

        A series is the words no sent raise has named yet. Returns "word-created" when
        the caller owes staff its ack, "word-touched" when the series already has one,
        "event"/"message" for a duplicate, "gone" when the handoff state ended between
        the caller's check and this claim (nothing written: the ordinary admission path
        decides the message).
        """
        with self._lock:
            try:
                row = self._db.execute(
                    "SELECT 1 FROM cases WHERE channel = ? AND thread_ts = ? AND state = 'open'"
                    " AND EXISTS (SELECT 1 FROM lead_runs l WHERE l.channel = cases.channel"
                    " AND l.thread_ts = cases.thread_ts AND l.state = 'handed_off')",
                    (channel, thread_ts)).fetchone()
                if row is None:
                    self._db.rollback()
                    return "gone"
                event_new = self._db.execute(
                    "INSERT OR IGNORE INTO events (event_id, seen_at) VALUES (?, ?)", (event_key, seen_at)
                ).rowcount == 1
                if not event_new:
                    self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                    self._db.commit()
                    return "event"
                message_new = self._db.execute(
                    "INSERT OR IGNORE INTO messages (channel, ts, seen_at) VALUES (?, ?, ?)", (channel, ts, seen_at)
                ).rowcount == 1
                acked = self._db.execute("SELECT 1 FROM case_words WHERE channel = ? AND thread_ts = ? AND raised = 0"
                                         " AND ack = 'done'", (channel, thread_ts)).fetchone() is not None
                if message_new:
                    if not acked:  # an ack Slack refused passes to this newer word of the same series
                        self._db.execute("UPDATE case_words SET ack = 'series' WHERE channel = ? AND thread_ts = ?"
                                         " AND raised = 0 AND ack = 'due'", (channel, thread_ts))
                    self._db.execute("INSERT INTO case_words (channel, thread_ts, ts, received_at, ack, ack_tried_at)"
                                     " VALUES (?, ?, ?, ?, ?, ?)",
                                     (channel, thread_ts, ts, now, "series" if acked else "due", now))
                self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                self._db.commit()
                if not message_new:
                    return "message"
                return "word-touched" if acked else "word-created"
            except BaseException:
                # Same contract as claim_and_finish_inbox: a real process stop
                # rolls the whole decision back, the row stays pending.
                self._db.rollback()
                raise

    def apply_work_runs_control(self, event_key: str, channel: str, ts: str, *,
                                stopped: bool, user_id: str, now: float,
                                seen_at: str = "",
                                reset_breaker_key: str | None = None) -> str | None:
        """ONE transaction: the stop valve, its control log row, the optional
        breaker-streak reset (slice 4, review 1), the event and channel+ts
        claims and the inbox delete — the whole «ходы стоп/пуск» command or
        nothing (a locked db leaves the inbox row pending for redelivery).
        """
        flag = 1 if stopped else 0
        with self._lock:
            try:
                event_new = self._db.execute(
                    "INSERT OR IGNORE INTO events (event_id, seen_at) VALUES (?, ?)", (event_key, seen_at)
                ).rowcount == 1
                if not event_new:
                    self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                    self._db.commit()
                    return "event"
                message_new = self._db.execute(
                    "INSERT OR IGNORE INTO messages (channel, ts, seen_at) VALUES (?, ?, ?)", (channel, ts, seen_at)
                ).rowcount == 1
                if message_new:
                    self._db.execute(
                        "INSERT INTO heartbeat (singleton, beat_at, work_runs_stopped)"
                        " VALUES (1, ?, ?) ON CONFLICT(singleton) DO UPDATE"
                        " SET work_runs_stopped = excluded.work_runs_stopped",
                        (now, flag),
                    )
                    self._db.execute(
                        "INSERT INTO work_runs_control_log (at, user_id, stopped) VALUES (?, ?, ?)",
                        (now, user_id, flag),
                    )
                    if not stopped and reset_breaker_key:
                        self._db.execute(
                            "INSERT INTO watch_meta (key, value) VALUES (?, 0.0)"
                            " ON CONFLICT(key) DO UPDATE SET value = 0.0",
                            (reset_breaker_key,),
                        )
                self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                self._db.commit()
                if not message_new:
                    return "message"
                return None
            except BaseException:
                # Same contract as claim_and_finish_inbox: a real process
                # stop rolls the whole command back, the row stays pending.
                self._db.rollback()
                raise

    def apply_work_item_retry(self, event_key: str, channel: str, ts: str, item_id: int, *,
                              do_requeue: bool, now: float,
                              seen_at: str = "") -> tuple[str | None, str]:
        """ONE transaction for `ход заново <id>` (slice 4, review 1):
        event + channel+ts dedup, optional terminal→queued reset, and inbox
        delete commit together — a locked db leaves the inbox row pending.
        """
        with self._lock:
            try:
                event_new = self._db.execute(
                    "INSERT OR IGNORE INTO events (event_id, seen_at) VALUES (?, ?)", (event_key, seen_at)
                ).rowcount == 1
                if not event_new:
                    self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                    self._db.commit()
                    return "event", "duplicate"
                message_new = self._db.execute(
                    "INSERT OR IGNORE INTO messages (channel, ts, seen_at) VALUES (?, ?, ?)", (channel, ts, seen_at)
                ).rowcount == 1
                outcome = "state"
                if message_new and do_requeue:
                    cursor = self._db.execute(
                        """UPDATE work_items SET state = 'queued', attempts = 0, branch = NULL,
                           pr = NULL, candidate_sha = NULL, reason = NULL, job = NULL,
                           built_at = NULL, built_sha = NULL, push_attempts = 0,
                           turn_deadline = NULL, updated_at = ?
                           WHERE id = ? AND state IN ('no-change', 'cancelled', 'failed', 'refused')""",
                        (now, int(item_id)),
                    )
                    outcome = "queued" if cursor.rowcount == 1 else "state"
                    if outcome == "queued":
                        gen_key = f"work-retry-gen:{int(item_id)}"
                        meta = self._db.execute(
                            "SELECT value FROM watch_meta WHERE key = ?", (gen_key,)
                        ).fetchone()
                        gen = int(meta[0]) + 1 if meta is not None else 1
                        self._db.execute(
                            "INSERT INTO watch_meta (key, value) VALUES (?, ?)"
                            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (gen_key, float(gen)),
                        )
                self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                self._db.commit()
                if not message_new:
                    return "message", "duplicate"
                return None, outcome
            except BaseException:
                self._db.rollback()
                raise

    def enqueue_and_finish_inbox(self, event_key: str, channel: str, ts: str, profile: str,
                                 payload: dict, *, now: str = "", provenance: dict | None = None,
                                 lead_activity: tuple[int, int, float] | None = None) -> str | None:
        """ONE transaction: the event claim, the channel+ts claim, the queue row,
        the inbox delete — and, with `provenance`, the immutable admission
        attribution row keyed by (channel, ts).

        The request becomes durable and stops being pending in the same
        commit (r7-A): a crash before it leaves the row in the inbox for the
        restart; a crash after it is a queued request the claims dedupe.
        The provenance row is INSERT-only: it is never updated, and a
        conflicting second insert (same channel+ts, different attribution)
        refuses admission but commits the event receipt and removes the inbox
        row. Returns None for queued, "event"/"message" for a duplicate, or
        "provenance" for a terminal refusal. A lead creation or touch replaces the ordinary queue row.
        """
        with self._lock:
            try:
                event_new = self._db.execute(
                    "INSERT OR IGNORE INTO events (event_id, seen_at) VALUES (?, ?)", (event_key, now)
                ).rowcount == 1
                if not event_new:
                    self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                    self._db.commit()
                    return "event"
                self._db.execute("SAVEPOINT admission")
                message_new = self._db.execute(
                    "INSERT OR IGNORE INTO messages (channel, ts, seen_at) VALUES (?, ?, ?)", (channel, ts, now)
                ).rowcount == 1
                if not message_new:
                    self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                    self._db.commit()
                    return "message"
                if provenance is not None:
                    try:
                        self._db.execute(
                            """INSERT INTO admission_provenance
                               (channel, ts, user, role, subtype, cls,
                                has_bot_id, has_app_id, has_bot_profile, event_id, recorded_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (channel, ts, provenance.get("user"), provenance.get("role"),
                             provenance.get("subtype"), provenance.get("cls"),
                             int(bool(provenance.get("has_bot_id"))), int(bool(provenance.get("has_app_id"))),
                             int(bool(provenance.get("has_bot_profile"))), provenance.get("event_id"),
                             time.time()),
                        )
                    except sqlite3.IntegrityError:
                        # Immutable by contract: a second, DIFFERENT attribution
                        # for the same (channel, ts) must never overwrite the
                        # first. Refuse the whole admission and log it.
                        self._db.execute("ROLLBACK TO admission")
                        self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                        self._db.commit()
                        logger.warning(
                            "admission provenance conflict refused: channel=%s ts=%s event_id=%s",
                            channel, ts, event_key,
                        )
                        return "provenance"
                thread_ts = payload.get("thread_ts") or ts
                lead_decision = self._lead_admit(channel, thread_ts, ts, payload["user"], *lead_activity) \
                    if lead_activity is not None else None
                if lead_decision is None:
                    self._db.execute(
                        "INSERT INTO queue (profile, payload, created) VALUES (?, ?, ?)",
                        (profile, json.dumps(payload, ensure_ascii=False), now),
                    )
                self._register_thread(channel, thread_ts, profile, None, ts)
                self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                self._db.commit()
                return lead_decision
            except BaseException:
                # BaseException, not Exception: a real process stop
                # (SystemExit/KeyboardInterrupt) rolls everything back,
                # leaving the row pending in the inbox, nothing claimed.
                self._db.rollback()
                raise

    def inbox_fail(self, event_key: str, profile: str, *, reason: str = "inbox-processing",
                   max_attempts: int = 3, now: str = "") -> bool:
        """ONE transaction: attempts+1; at max_attempts the row moves to failed_requests.

        A processing exception leaves the row pending with one more attempt;
        after `max_attempts` failures the row is dropped and recorded in
        failed_requests (profile, event id and reason only — never message
        text) in the SAME transaction, so `status` shows it. Returns True
        when the row was dropped, False when it stays for a retry.
        """
        with self._lock:
            try:
                row = self._db.execute(
                    "SELECT attempts FROM inbox WHERE event_key = ?", (event_key,)
                ).fetchone()
                if row is None:
                    self._db.commit()
                    return False  # already decided elsewhere: nothing to fail
                attempts = int(row[0]) + 1
                if attempts >= max_attempts:
                    self._db.execute(
                        "INSERT INTO failed_requests (profile, event_id, reason, created) VALUES (?, ?, ?, ?)",
                        (profile, event_key, reason, now),
                    )
                    self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                    self._db.commit()
                    return True
                self._db.execute(
                    "UPDATE inbox SET attempts = ? WHERE event_key = ?", (attempts, event_key)
                )
                self._db.commit()
                return False
            except BaseException:
                self._db.rollback()
                raise

    def set_ack_ts(self, event_id: str, ack_ts: str) -> None:
        """Attach the text ack's ts to the queued row (the answer replaces the ack in place).

        The queue row is written before the ack is posted — the request is
        durable first, the ack is cosmetic — so its ts lands here afterwards;
        a row already drained matches nothing and the answer simply opens
        the thread.
        """
        with self._lock:
            self._db.execute(
                "UPDATE queue SET payload = json_set(payload, '$.ack_ts', ?)"
                " WHERE json_extract(payload, '$.event_id') = ?",
                (ack_ts, event_id),
            )
            self._db.commit()

    # --- known threads ----------------------------------------------------
    def remember_thread(self, channel: str, thread_ts: str, profile: str | None = None,
                        *, now: float | None = None, trigger_ts: str | None = None,
                        reply_cursor: str | None = None) -> None:
        """Record the thread. The first non-empty profile sticks; a later call does not clear it.

        served_at (epoch seconds) records when the bot last served this
        thread; the catch-up pass uses it to pick the threads worth
        re-checking and never touches rows older than its window.
        trigger_ts (r8 review) is the IMMUTABLE ts of the message that made
        the bot join the thread: the live admission compares a plain reply
        against it. reply_cursor defaults to the trigger at registration, unless history
        discovery supplies the current reply — NOT the thread root; replies older than the trigger
        were never addressed to the bot and never become requests. A later
        remember_thread never moves either (that would skip unread
        replies); only the catch-up walk advances the cursor, page by page.
        Without a usable trigger the registration moment is the cursor.
        """
        with self._lock:
            self._register_thread(channel, thread_ts, profile, now, trigger_ts, reply_cursor)
            self._db.commit()

    def _register_thread(self, channel, thread_ts, profile, now, trigger_ts, reply_cursor=None):
        served_at = time.time() if now is None else now
        trigger = _valid_ts(trigger_ts) or _slack_ts(served_at)
        cursor = _valid_ts(reply_cursor) or trigger
        self._db.execute(
            """INSERT INTO threads (channel, thread_ts, profile, served_at, reply_cursor, trigger_ts)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(channel, thread_ts) DO UPDATE SET
               profile = COALESCE(threads.profile, excluded.profile),
               served_at = excluded.served_at,
               reply_cursor = COALESCE(threads.reply_cursor, excluded.reply_cursor)""",
            (channel, thread_ts, profile, served_at, cursor, trigger),
        )

    def thread_profile(self, channel: str, thread_ts: str) -> str | None:
        """The profile that first served this thread, or None when it was only discovered."""
        with self._lock:
            row = self._db.execute(
                "SELECT profile FROM threads WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            ).fetchone()
        if row is None or not row[0]:
            return None
        return row[0]

    def known_thread(self, channel: str, thread_ts: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM threads WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            ).fetchone()
        return row is not None

    def latest_threads(self, channel: str, *, before_ts: str, limit: int) -> list[str]:
        """Up to `limit` known threads of the channel strictly older than before_ts, newest first.

        The prefilter uses it for a top-level DM: the bot answers DMs in
        threads, so a question it asked sits in one of the newest earlier
        threads. Compared numerically (Slack ts are decimal strings).
        """
        bound = _valid_ts(before_ts)
        if bound is None:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT thread_ts FROM threads WHERE channel = ?", (channel,)
            ).fetchall()
        found = []
        for (thread_ts,) in rows:
            value = _valid_ts(thread_ts)
            if value is not None and float(value) < float(bound):
                found.append((float(value), value))
        found.sort(reverse=True)
        return [value for _number, value in found[:max(int(limit), 0)]]

    def thread_trigger(self, channel: str, thread_ts: str) -> str | None:
        """The thread's IMMUTABLE trigger ts (r8 review): what the live
        admission compares a plain reply against. Never moves once written;
        legacy rows carry their migration-moment cursor here."""
        with self._lock:
            row = self._db.execute(
                "SELECT trigger_ts FROM threads WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            ).fetchone()
        return str(row[0]) if row is not None and row[0] else None

    def work_trigger(self, channel: str, thread_ts: str) -> str:
        """The complaint a worker of this thread is to fix: the one its case answers, else the thread's trigger."""
        case = self.case(channel, thread_ts)
        return (case and case["trigger_ts"]) or self.thread_trigger(channel, thread_ts) or thread_ts

    def thread_reply_cursor(self, channel: str, thread_ts: str) -> str | None:
        """The thread's durable catch-up cursor: the oldest ts still owed a walk."""
        with self._lock:
            row = self._db.execute(
                "SELECT reply_cursor FROM threads WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            ).fetchone()
        return str(row[0]) if row is not None and row[0] else None

    def advance_reply_cursor(self, channel: str, thread_ts: str, cursor: str) -> None:
        """Move the thread's reply cursor forward in ONE transaction (r7-B).

        Called only by the catch-up walk, after a replies page whose
        messages all landed in the inbox: conversations.replies serves the
        oldest messages first, so the new cursor is always newer than the
        stored one and a capped or failed walk simply continues from it on
        the next pass.
        """
        with self._lock:
            self._db.execute(
                "UPDATE threads SET reply_cursor = ? WHERE channel = ? AND thread_ts = ?",
                (cursor, channel, thread_ts),
            )
            self._db.commit()

    def forget_thread(self, channel: str, thread_ts: str) -> None:
        """Drop the thread record: Slack no longer has it, so it is never scanned again."""
        with self._lock:
            self._db.execute("DELETE FROM threads WHERE channel = ? AND thread_ts = ?",
                             (channel, thread_ts))
            self._db.commit()

    def recent_served_threads(self, served_after: float) -> list[tuple[str, str]]:
        """Threads the bot served at/after served_after (epoch seconds).

        Rows without served_at (recorded before the column existed) are
        backfilled by the migration, so they age out through the normal
        window instead of being skipped for ever.
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT channel, thread_ts FROM threads WHERE served_at IS NOT NULL AND served_at >= ?",
                (served_after,),
            ).fetchall()
        return [(row[0], row[1]) for row in rows]

    # --- catch-up watermarks ----------------------------------------------
    def catchup_watermark(self, channel: str) -> int | None:
        """The channel's catch-up watermark (exclusive oldest, µs since epoch)."""
        with self._lock:
            row = self._db.execute(
                "SELECT watermark FROM catchup_watermarks WHERE channel = ?", (channel,)
            ).fetchone()
        return int(row[0]) if row is not None else None

    def set_catchup_watermark(self, channel: str, watermark: int) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO catchup_watermarks (channel, watermark) VALUES (?, ?)
                   ON CONFLICT(channel) DO UPDATE SET watermark = excluded.watermark""",
                (channel, int(watermark)),
            )
            self._db.commit()

    def catchup_resume(self, channel: str) -> tuple[int, int] | None:
        """The channel's capped-walk resume point (resume_latest, high_mark), µs.

        resume_latest is the oldest ts a capped pass fetched (everything at or
        above it, up to high_mark, has been read and settled); high_mark is the
        newest ts it fetched. None when no walk is being resumed.
        """
        with self._lock:
            row = self._db.execute(
                "SELECT resume_latest, high_mark FROM catchup_resume WHERE channel = ?",
                (channel,),
            ).fetchone()
        return (int(row[0]), int(row[1])) if row is not None else None

    def set_catchup_resume(self, channel: str, resume_latest: int, high_mark: int) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO catchup_resume (channel, resume_latest, high_mark) VALUES (?, ?, ?)
                   ON CONFLICT(channel) DO UPDATE SET
                   resume_latest = excluded.resume_latest,
                   high_mark = excluded.high_mark""",
                (channel, int(resume_latest), int(high_mark)),
            )
            self._db.commit()

    def clear_catchup_resume(self, channel: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM catchup_resume WHERE channel = ?", (channel,))
            self._db.commit()

    # --- answer cache -----------------------------------------------------
    def cache_put(self, user: str, channel: str, thread_ts: str, question: str, answer: str, *, now: float) -> None:
        """Cache an answer for the identical question in one conversation within the TTL.

        An EMPTY answer is never cached (r8): a cache hit must always be a
        deliverable answer — an empty one posted nothing while its row was
        settled as delivered, silently losing the request.
        """
        if not isinstance(answer, str) or not answer:
            return
        thread = thread_ts if isinstance(thread_ts, str) else ""
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO cache (user, channel, thread_ts, question, answer, created) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (user, channel, thread, normalize_question(question), answer, now),
            )
            self._db.commit()

    def cache_get(self, user: str, channel: str, thread_ts: str, question: str, *, now: float,
                  ttl: int = CACHE_TTL_S) -> str | None:
        thread = thread_ts if isinstance(thread_ts, str) else ""
        with self._lock:
            row = self._db.execute(
                "SELECT answer, created FROM cache WHERE user = ? AND channel = ? AND thread_ts = ? "
                "AND question = ?",
                (user, channel, thread, normalize_question(question)),
            ).fetchone()
        if row is None or now - row[1] > ttl:
            return None
        return row[0]

    # --- turn queue -------------------------------------------------------
    def enqueue(self, profile: str, payload: dict, *, now: str = "") -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO queue (profile, payload, created) VALUES (?, ?, ?)",
                (profile, json.dumps(payload, ensure_ascii=False), now),
            )
            self._db.commit()

    def peek_batch(self, profile: str) -> list[tuple[int, dict]]:
        """Pending events of one profile in arrival order, still in the queue.

        The turn runner peeks, runs the turn and only then drops the rows, so
        a listener stopped mid-turn leaves its request queued for the next
        start instead of losing it (P2).
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT id, payload FROM queue WHERE profile = ? ORDER BY id", (profile,)
            ).fetchall()
        return [(int(row[0]), json.loads(row[1])) for row in rows]

    def drop_queued(self, ids: list[int]) -> None:
        """Remove exactly the queue rows whose turn finished."""
        marks_ids = [int(row_id) for row_id in ids]
        if not marks_ids:
            return
        with self._lock:
            marks = ",".join("?" * len(marks_ids))
            self._db.execute(f"DELETE FROM queue WHERE id IN ({marks})", marks_ids)
            self._db.commit()

    def pop_batch(self, profile: str) -> list[dict]:
        """All pending events of one profile, in arrival order; removed atomically."""
        rows = self.peek_batch(profile)
        self.drop_queued([row_id for row_id, _payload in rows])
        return [payload for _row_id, payload in rows]

    def settle_turn(self, done_ids: list[int], failed_ids: list[int], *, profile: str,
                    max_attempts: int, reason: str = "turn-failed", now: str = "") -> list[tuple[int, dict, int]]:
        """ONE transaction (r7-C): settle a turn's queue rows together.

        One turn is one thread, so its rows share one outcome: the done rows
        are deleted; every failed row (the turn raised, its answer's first
        part was not delivered, or Slack rejected the failure notice) counts
        attempts+1 — and a failed row whose attempts reach `max_attempts` is
        deleted and recorded in failed_requests INSTEAD of counting, in this
        same transaction (r5-B: the drop and the record commit together or
        not at all). This is the only path that deletes or counts a queue
        row. Returns the exhausted rows (row id, payload, attempts) in
        arrival order; the caller only audits them.
        """
        done = [int(row_id) for row_id in done_ids]
        failed = [int(row_id) for row_id in failed_ids]
        if not done and not failed:
            return []
        with self._lock:
            try:
                if done:
                    marks = ",".join("?" * len(done))
                    self._db.execute(f"DELETE FROM queue WHERE id IN ({marks})", done)
                exhausted: list[tuple[int, dict, int]] = []
                for row_id in failed:
                    row = self._db.execute(
                        "SELECT payload, attempts FROM queue WHERE id = ?", (row_id,)
                    ).fetchone()
                    if row is None:
                        continue  # already settled elsewhere: nothing to count
                    attempts = int(row[1]) + 1
                    if attempts < max_attempts:
                        self._db.execute(
                            "UPDATE queue SET attempts = ? WHERE id = ?", (attempts, row_id)
                        )
                        continue
                    payload = json.loads(row[0])
                    self._db.execute(
                        "INSERT INTO failed_requests (profile, event_id, reason, created) VALUES (?, ?, ?, ?)",
                        (profile, payload["event_id"], reason, now),
                    )
                    self._db.execute("DELETE FROM queue WHERE id = ?", (row_id,))
                    exhausted.append((row_id, payload, attempts))
                self._db.commit()
            except BaseException:
                # The whole settlement rolls back together: rows never lose
                # their place to a half-committed outcome (and a real process
                # stop rolls back the same way).
                self._db.rollback()
                raise
        return exhausted

    def queue_length(self, profile: str) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) FROM queue WHERE profile = ?", (profile,)).fetchone()
        return int(row[0])

    def queued_profiles(self) -> list[str]:
        """Profiles with at least one queued request, in arrival order.

        The catch-up drain uses this to start the turn runner for every
        profile a stopped listener left queued rows for.
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT profile FROM queue GROUP BY profile ORDER BY MIN(id)"
            ).fetchall()
        return [row[0] for row in rows]

    # --- failed requests (dropped after bounded retries) ------------------
    def record_failed_request(self, profile: str, event_id: str, reason: str, *, now: str = "") -> None:
        """Record a dropped request so `status` can show it: counts only.

        No message text is stored, and no ids of people: the event id and the
        reason are enough for the owner to ask for the rest in the logs.
        """
        with self._lock:
            self._db.execute(
                "INSERT INTO failed_requests (profile, event_id, reason, created) VALUES (?, ?, ?, ?)",
                (profile, event_id, reason, now),
            )
            self._db.commit()


    def failed_request_count(self, profile: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) FROM failed_requests WHERE profile = ?", (profile,)
            ).fetchone()
        return int(row[0])

    def try_begin_quiet_retry(self, event_ids: list[str]) -> bool:
        """Spend the one quiet retry per request id; False only when every id spent."""
        ids = [event_id for event_id in event_ids if event_id]
        if not ids:
            return False
        with self._lock:
            try:
                marks = ",".join("?" * len(ids))
                spent = {
                    row[0] for row in self._db.execute(
                        f"SELECT event_id FROM quiet_retry_spent WHERE event_id IN ({marks})", ids,
                    ).fetchall()
                }
                unspent = [event_id for event_id in ids if event_id not in spent]
                if not unspent:
                    self._db.commit()
                    return False
                for event_id in unspent:
                    self._db.execute("INSERT INTO quiet_retry_spent (event_id) VALUES (?)", (event_id,))
                self._db.commit()
                return True
            except BaseException:
                self._db.rollback()
                raise

    def settle_quiet_exhausted(self, row_ids: list[int], *, profile: str, reason: str, now: str = "") -> None:
        """Drop queued rows into failed_requests without MAX_FAILED_ATTEMPTS."""
        ids = [int(row_id) for row_id in row_ids]
        if not ids:
            return
        with self._lock:
            try:
                for row_id in ids:
                    row = self._db.execute("SELECT payload FROM queue WHERE id = ?", (row_id,)).fetchone()
                    if row is None:
                        continue
                    payload = json.loads(row[0])
                    self._db.execute(
                        "INSERT INTO failed_requests (profile, event_id, reason, created) VALUES (?, ?, ?, ?)",
                        (profile, payload["event_id"], reason, now),
                    )
                    self._db.execute("DELETE FROM queue WHERE id = ?", (row_id,))
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    # --- sessions ---------------------------------------------------------
    def begin_turn(self, profile: str, day: str, authority: str = "report", *, now: str = "") -> tuple[int, str]:
        """Returns (turns_done_before, "fresh" | "resumed" | "closed").

        "closed" means the day was already wrapped up: the caller must move
        the conversation to the next day's session instead of resuming a
        closed one.
        """
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO sessions (profile, authority, day, opened_at) VALUES (?, ?, ?, ?)",
                (profile, authority, day, now),
            )
            self._db.commit()
            row = self._db.execute(
                "SELECT turns, closed_at FROM sessions WHERE profile = ? AND authority = ? AND day = ?", (profile, authority, day)
            ).fetchone()
        if row[1] is not None:
            return row[0], "closed"
        return row[0], "fresh" if row[0] == 0 else "resumed"

    def session_read_channel(self, profile: str, day: str, authority: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT channel_read FROM sessions WHERE profile = ? AND day = ? AND authority = ?",
                (profile, day, authority),
            ).fetchone()
        return row is None or bool(row[0])  # fail closed if trusted session state is missing

    def end_turn(self, profile: str, day: str, *, authority: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE sessions SET turns = turns + 1 WHERE profile = ? AND authority = ? AND day = ?", (profile, authority, day)
            )
            self._db.commit()

    def day_status(self, profile: str, day: str, *, authority: str) -> tuple[str, int]:
        with self._lock:
            row = self._db.execute(
                "SELECT closed_at, turns FROM sessions WHERE profile = ? AND authority = ? AND day = ?", (profile, authority, day)
            ).fetchone()
        if row is None:
            return ("none", 0)
        return ("closed" if row[0] else "open", row[1])

    def close_day(self, profile: str, day: str, authority: str = "report", *, now: str | None = None) -> None:
        stamp = now or datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
        with self._lock:
            self._db.execute(
                "UPDATE sessions SET closed_at = ? WHERE profile = ? AND authority = ? AND day = ?", (stamp, profile, authority, day)
            )
            self._db.commit()

    def open_previous_days(self, before_day: str) -> list[tuple[str, str, str]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT profile, authority, day FROM sessions WHERE day < ? AND closed_at IS NULL AND turns > 0 ORDER BY day, profile, authority",
                (before_day,),
            ).fetchall()
        return [(row[0], row[1], row[2]) for row in rows]

    def wrapup_notified(self, profile: str, day: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM wrapup_notifications WHERE profile = ? AND day = ?", (profile, day)).fetchone() is not None

    def mark_wrapup_notified(self, profile: str, day: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO wrapup_notifications VALUES (?, ?)", (profile, day))
            self._db.commit()

    def close_stale_days(self, before_day: str, *, now: str | None = None) -> list[tuple[str, str, str]]:
        """Mark every earlier still-open session closed (catch-up after midnight).

        Returns the (profile, authority, day) triples that were closed so the caller can
        audit them. A stale day gets no model turn: the day is gone, only the
        bookkeeping closes.
        """
        stamp = now or datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
        with self._lock:
            rows = self._db.execute(
                "SELECT profile, authority, day FROM sessions WHERE day < ? AND closed_at IS NULL AND turns > 0",
                (before_day,),
            ).fetchall()
            for profile, authority, day in rows:
                self._db.execute(
                    "UPDATE sessions SET closed_at = ? WHERE profile = ? AND authority = ? AND day = ?",
                    (stamp, profile, authority, day),
                )
            self._db.commit()
        return [(row[0], row[1], row[2]) for row in rows]

    # --- turn registry (trusted hh-say targets, written by the listener) ---
    def open_turn(self, turn_id: str, profile: str, targets: list, *, authority: str, now: str = "",
                  complaint: str = "", trigger_ts: str | None = None) -> None:
        """Register trusted targets and, for site intake, the triggering staff message."""
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO turn_targets (turn_id, profile, targets, opened_at, authority, complaint, trigger_ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (turn_id, profile, json.dumps(targets, ensure_ascii=False), now, authority, complaint, _valid_ts(trigger_ts)),
            )
            self._db.commit()

    def turn_info(self, turn_id: str) -> dict | None:
        """The trusted record for a turn id: profile, targets, whether it is closed."""
        with self._lock:
            row = self._db.execute(
                "SELECT profile, targets, closed_at, posts, authority, summary_delivered, reads, ops_notice, trigger_ts, "
                "say_attempts, say_text, say_text_count FROM turn_targets WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "profile": row[0],
            "targets": json.loads(row[1]),
            "closed": row[2] is not None,
            "posts": row[3],
            "authority": row[4],
            "summary_delivered": bool(row[5]),
            "reads": bool(row[6]),
            "ops_notice": bool(row[7] & 1),
            "ops_owner_notice": bool(row[7] & 2),
            "trigger_ts": row[8],
            "say_attempts": row[9],
            "say_text": row[10],
            "say_text_count": row[11],
        }

    def mark_turn_read(self, turn_id: str) -> bool:
        """Mark that this turn fetched channel text via hh-read (trusted state).

        The turn runner then keeps the model answer out of the answer cache:
        an answer that quoted the channel may carry customer names/phones.
        False for an unknown turn id.
        """
        with self._lock:
            cursor = self._db.execute(
                "UPDATE turn_targets SET reads = 1 WHERE turn_id = ?", (turn_id,)
            )
            row = self._db.execute(
                "SELECT profile, authority, opened_at, targets FROM turn_targets WHERE turn_id = ?", (turn_id,)
            ).fetchone()
            if row:
                profile, authority, day, targets = row
                slots = json.loads(targets)
                if slots and len(slots[0]) >= 3:
                    self._db.execute(
                        "UPDATE sessions SET channel_read = 1 WHERE profile = ? AND authority = ? AND day = ?",
                        (profile, session_authority(authority, slots[0][2]), day),
                    )
            self._db.commit()
            return cursor.rowcount == 1

    def record_ops_notice(self, turn_id: str, *, staff: bool) -> None:
        """Only the staff post counts as answering the turn."""
        with self._lock, self._db:
            if staff:
                self._db.execute("UPDATE turn_targets SET ops_notice = ops_notice | 1, posts = posts + 1 "
                                 "WHERE turn_id = ? AND closed_at IS NULL", (turn_id,))
            else:
                self._db.execute("UPDATE turn_targets SET ops_notice = ops_notice | 2, ops_owner_alert = NULL "
                                 "WHERE turn_id = ?", (turn_id,))

    def claim_site_owner_handoff(self, key: tuple[str, str, str]) -> bool:
        """Claim before sending: even an ambiguous Slack timeout must not re-tag the owner."""
        with self._lock, self._db:
            return self._claim_site_owner_handoff(key)

    def _claim_site_owner_handoff(self, key: tuple[str, str, str]) -> bool:
        return self._db.execute(
            "INSERT OR IGNORE INTO site_complaint_handoffs (channel, thread_ts, trigger_ts) VALUES (?, ?, ?)",
            key,
        ).rowcount == 1

    def site_owner_handoff_claimed(self, key: tuple[str, str, str]) -> bool:
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM site_complaint_handoffs WHERE (channel, thread_ts, trigger_ts) = (?, ?, ?)", key,
            ).fetchone() is not None

    def site_owner_handoff_delivered(self, key: tuple[str, str, str]) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT delivered FROM site_complaint_handoffs WHERE (channel, thread_ts, trigger_ts) = (?, ?, ?)",
                key,
            ).fetchone()
        return bool(row and row[0])

    def record_site_owner_handoff(self, key: tuple[str, str, str]) -> None:
        with self._lock, self._db:
            self._mark_site_owner_handoff_delivered(key)

    def _mark_site_owner_handoff_delivered(self, key: tuple[str, str, str]) -> None:
        self._db.execute(
            "UPDATE site_complaint_handoffs SET delivered = 1 WHERE (channel, thread_ts, trigger_ts) = (?, ?, ?)",
            key,
        )

    def recover_site_owner_handoff(self, key: tuple[str, str, str], *, delivered: bool) -> None:
        with self._lock, self._db:
            if delivered:
                self._mark_site_owner_handoff_delivered(key)
            else:
                self._db.execute(
                    "DELETE FROM site_complaint_handoffs WHERE (channel, thread_ts, trigger_ts) = (?, ?, ?) "
                    "AND delivered = 0", key,
                )

    def queue_ops_owner_alert(self, turn_id: str, fields: list[str], max_attempts: int, *,
                              handoff: bool = False) -> None:
        with self._lock, self._db:
            row = self._db.execute("SELECT complaint FROM turn_targets WHERE turn_id = ?", (turn_id,)).fetchone()
            if row and row[0]:
                fields = [*fields, row[0]]
            if handoff:
                # The handoff alert takes priority over an earlier read-op alert in this turn.
                self._db.execute("UPDATE turn_targets SET ops_owner_alert = ?, ops_alert_attempts = 0, "
                                 "ops_notice = ops_notice | 4 WHERE turn_id = ? AND closed_at IS NULL "
                                 "AND (ops_notice & 4) = 0", (json.dumps(fields), turn_id))
            else:
                self._db.execute("UPDATE turn_targets SET ops_owner_alert = ? WHERE turn_id = ? AND closed_at IS NULL "
                                 "AND (ops_notice & 6) = 0 AND ops_owner_alert IS NULL AND ops_alert_attempts < ?",
                                 (json.dumps(fields), turn_id, max_attempts))

    def pending_ops_owner_alerts(self, max_attempts: int) -> list[str]:
        with self._lock:
            rows = self._db.execute("SELECT turn_id FROM turn_targets WHERE ops_owner_alert IS NOT NULL "
                                    "AND ops_alert_attempts < ? ORDER BY rowid LIMIT 3", (max_attempts,)).fetchall()
        return [row[0] for row in rows]

    def take_ops_owner_alert(self, turn_id: str, max_attempts: int) -> list[str] | None:
        with self._lock, self._db:
            row = self._db.execute("UPDATE turn_targets SET ops_alert_attempts = ops_alert_attempts + 1 "
                                   "WHERE turn_id = ? AND ops_owner_alert IS NOT NULL AND ops_alert_attempts < ? "
                                   "RETURNING ops_owner_alert, ops_alert_attempts", (turn_id, max_attempts)).fetchone()
            if row and row[1] >= max_attempts:
                self._db.execute(
                    "UPDATE turn_targets SET ops_owner_alert = NULL, complaint = '' WHERE turn_id = ?", (turn_id,),
                )
        return json.loads(row[0]) if row else None

    def count_turn_post(self, turn_id: str, *, summary: bool = False) -> bool:
        """Count one successful post for an open turn; False for unknown/closed ids."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE turn_targets SET posts = posts + 1, summary_delivered = MAX(summary_delivered, ?) WHERE turn_id = ? AND closed_at IS NULL",
                (int(summary), turn_id),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def count_turn_attempt(self, turn_id: str) -> bool:
        """Count one hh-say delivery attempt for an open turn (round 6 #832).

        The attempt is counted BEFORE the send: a post Slack rejected must
        read at the turn level as a failed delivery, never as the model's
        chosen silence. False for unknown or closed ids, like posts."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE turn_targets SET say_attempts = say_attempts + 1 WHERE turn_id = ? AND closed_at IS NULL",
                (turn_id,),
            )
            self._db.commit()
            return cursor.rowcount == 1

    def record_say_text(self, turn_id: str, text: str) -> None:
        """Remember the text one delivered hh-say post carried (round 6 #832).

        The first delivered text is kept; a second delivered post makes the
        turn's answer ambiguous, so say_text_count grows past 1 and the
        answer cache seeds nothing for that turn."""
        with self._lock:
            self._db.execute(
                "UPDATE turn_targets SET say_text_count = say_text_count + 1, "
                "say_text = CASE WHEN say_text_count = 0 THEN ? ELSE say_text END "
                "WHERE turn_id = ? AND closed_at IS NULL",
                (text, turn_id),
            )
            self._db.commit()

    @contextlib.contextmanager
    def turn_post_lock(self, turn_id: str):
        """Serialize post and close across listener and wrap-up processes."""
        if self._turn_lock_dir is None:
            # In-memory store: per-turn in-process lock, never the filesystem.
            with self._turn_locks_guard:
                turn_lock = self._turn_locks.setdefault(turn_id, threading.Lock())
            with turn_lock:
                yield
            return
        self._turn_lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        name = hashlib.sha256(turn_id.encode()).hexdigest()
        fd = os.open(self._turn_lock_dir / name, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def clear_turn_say_text(self, turn_id: str) -> None:
        """Drop transient hh-say text after the turn outcome and cache decision (r7 #832)."""
        with self._lock:
            self._db.execute(
                "UPDATE turn_targets SET say_text = NULL, say_text_count = 0 WHERE turn_id = ?",
                (turn_id,),
            )
            self._db.commit()

    def close_turn(self, turn_id: str, *, now: str = "") -> None:
        with self.turn_post_lock(turn_id), self._lock:
            self._db.execute(
                "UPDATE turn_targets SET closed_at = ?, complaint = '' WHERE turn_id = ? AND closed_at IS NULL",
                (now, turn_id),
            )
            self._db.execute("DELETE FROM turn_threads WHERE turn_id = ?", (turn_id,))
            self._db.commit()

    # --- thread roots delivered to a turn by trusted reads (hh-say --thread) ---
    def record_turn_threads(self, turn_id: str, channel: str, ts_list: list[str]) -> int:
        """Remember which thread roots of `channel` a trusted hh-read delivered.

        hh-say --thread may only name a ts the turn itself owns (a target) or
        one recorded here: the reply then lands in a complaint thread of the
        SAME channel the read saw. Closed turns record nothing (the read
        handler checks, this guard keeps the promise at the store too).
        """
        rows = [(turn_id, channel, ts) for ts in dict.fromkeys(ts_list) if isinstance(ts, str) and ts]
        if not rows:
            return 0
        with self._lock:
            open_row = self._db.execute(
                "SELECT 1 FROM turn_targets WHERE turn_id = ? AND closed_at IS NULL", (turn_id,)
            ).fetchone()
            if open_row is None:
                return 0
            self._db.executemany("INSERT OR IGNORE INTO turn_threads VALUES (?, ?, ?)", rows)
            self._db.commit()
            return len(rows)

    def turn_thread_known(self, turn_id: str, channel: str, ts: str) -> bool:
        """True when this turn's trusted read delivered that thread root."""
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM turn_threads WHERE turn_id = ? AND channel = ? AND ts = ?",
                (turn_id, channel, ts),
            ).fetchone() is not None

    # --- restart-self claim (one scheduled restart at a time) ---
    def claim_restart(self, *, now: float | None = None, within_s: float = 300.0) -> bool:
        """True once per scheduling window: restart-self may proceed.

        The listener restarts RESTART_DELAY_S after the claim; the window is
        wider so a second request right after a finished restart is also
        refused for a while, and a failed scheduling can release the claim.
        """
        moment = time.time() if now is None else now
        with self._lock:
            row = self._db.execute("SELECT claimed_at FROM ops_restart WHERE id = 1").fetchone()
            if row is not None and moment - row[0] < within_s:
                return False
            self._db.execute("INSERT OR REPLACE INTO ops_restart (id, claimed_at) VALUES (1, ?)", (moment,))
            self._db.commit()
            return True

    def release_restart(self) -> None:
        """Give the claim back after a failed scheduling (retry allowed)."""
        with self._lock:
            self._db.execute("DELETE FROM ops_restart WHERE id = 1")
            self._db.commit()

    def close_all_open_turns(self, *, now: str = "") -> None:
        """Startup hygiene: no turn can be running when the single listener boots."""
        with self._lock:
            self._db.execute(
                "UPDATE turn_targets SET closed_at = ?, complaint = '', "
                "say_text = NULL, say_text_count = 0, say_attempts = 0 "
                "WHERE closed_at IS NULL",
                (now,),
            )
            self._db.commit()

    # --- watch mode (26.11.2026) --------------------------------------------
    def watch_enabled_at(self, *, now: float) -> float:
        """The moment watch mode was first switched on; set once, never moved."""
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO watch_meta (key, value) VALUES ('enabled_at', ?)", (now,))
            self._db.commit()
            row = self._db.execute("SELECT value FROM watch_meta WHERE key = 'enabled_at'").fetchone()
        return float(row[0])

    def watch_enabled_mark(self) -> float | None:
        """The enabled-at mark without setting it (None before the first watch event)."""
        with self._lock:
            row = self._db.execute("SELECT value FROM watch_meta WHERE key = 'enabled_at'").fetchone()
        return None if row is None else float(row[0])

    def watch_candidate_and_finish_inbox(self, event_key: str, channel: str, ts: str,
                                         batch_key: str, payload: dict, *, now: float,
                                         day: str = "") -> bool:
        """ONE transaction: the channel+ts claim, the pending candidate, the inbox delete.

        False when the message was already claimed (a redelivery or a
        catch-up copy after a restart): the inbox row is still removed.
        """
        with self._lock:
            try:
                fresh = self._db.execute(
                    "INSERT OR IGNORE INTO messages (channel, ts, seen_at) VALUES (?, ?, ?)",
                    (channel, ts, day),
                ).rowcount == 1
                if fresh:
                    self._db.execute(
                        "INSERT OR IGNORE INTO watch_pending (channel, ts, batch_key, queued_at, payload)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (channel, ts, batch_key, now, json.dumps(payload, ensure_ascii=False)),
                    )
                self._db.execute("DELETE FROM inbox WHERE event_key = ?", (event_key,))
                self._db.commit()
            except BaseException:
                with contextlib.suppress(Exception):
                    self._db.rollback()
                raise
        return fresh

    def watch_triage_failed(self, key: str) -> int:
        """One more failed triage of a batch; the durable count (survives a restart)."""
        with self._lock:
            self._db.execute(
                "INSERT INTO watch_counters (key, value) VALUES (?, 1)"
                " ON CONFLICT(key) DO UPDATE SET value = value + 1", (f"fail:{key}",))
            self._db.commit()
            row = self._db.execute("SELECT value FROM watch_counters WHERE key = ?", (f"fail:{key}",)).fetchone()
        return int(row[0])

    def watch_triage_clear(self, key: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM watch_counters WHERE key = ?", (f"fail:{key}",))
            self._db.commit()

    def watch_triage_take(self, day: str, limit: int) -> bool:
        """Take one triage call of the day's budget; False once `limit` calls were made."""
        key = f"triage:{day}"
        with self._lock:
            row = self._db.execute("SELECT value FROM watch_counters WHERE key = ?", (key,)).fetchone()
            if row is not None and int(row[0]) >= limit:
                return False
            self._db.execute(
                "INSERT INTO watch_counters (key, value) VALUES (?, 1)"
                " ON CONFLICT(key) DO UPDATE SET value = value + 1", (key,))
            # Old day counters are dropped: the table stays a handful of rows.
            self._db.execute("DELETE FROM watch_counters WHERE key LIKE 'triage:%' AND key != ?", (key,))
            self._db.commit()
        return True

    def site_checkout_take(self, day: str, limit: int) -> bool:
        """Take one site-checkout probe of the day's budget; False once
        `limit` runs were made. Same counter table as the triage budget,
        its own key namespace."""
        key = f"sitecheckout:{day}"
        with self._lock:
            row = self._db.execute("SELECT value FROM watch_counters WHERE key = ?", (key,)).fetchone()
            if row is not None and int(row[0]) >= limit:
                return False
            self._db.execute(
                "INSERT INTO watch_counters (key, value) VALUES (?, 1)"
                " ON CONFLICT(key) DO UPDATE SET value = value + 1", (key,))
            # Old day counters are dropped: the table stays a handful of rows.
            self._db.execute("DELETE FROM watch_counters WHERE key LIKE 'sitecheckout:%' AND key != ?", (key,))
            self._db.commit()
        return True

    def watch_pending_rows(self) -> list[tuple[int, str, float, dict]]:
        """(id, batch_key, queued_at, payload) of every waiting candidate, oldest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, batch_key, queued_at, payload FROM watch_pending ORDER BY id").fetchall()
        return [(row[0], row[1], row[2], json.loads(row[3])) for row in rows]

    def _watch_queue_insert(self, item: dict, *, now: float) -> bool:
        return self._db.execute(
            "INSERT OR IGNORE INTO watch_queue (channel, ts, who, summary, permalink,"
            " route, urgency, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (item["channel"], item["ts"], item["who"], item["summary"],
             item["permalink"], item["route"], item["urgency"], now),
        ).rowcount == 1

    def watch_enqueue_item(self, item: dict, *, now: float, carried: bool = False,
                           later_in: str | None = None, claim: tuple[str, str, str] | None = None) -> bool | None:
        """Idempotent watch_queue row (channel+ts); returns True when newly inserted.

        carried: a case takes it (watch_carry), so no digest may see it even for a moment.
        later_in: the thread whose case must know, in the same transaction, that this came after its ticket.
        claim: the site handoff this row belongs to; None is returned, and nothing written, when it was
        claimed before. One transaction: a claim without its row would lose the complaint.
        """
        with self._lock:
            try:
                if claim is not None and not self._claim_site_owner_handoff(claim):
                    self._db.rollback()
                    return None
                added = self._watch_queue_insert(item, now=now)
                if added and carried:
                    self._watch_carry(item["channel"], item["ts"], True, now)
                if later_in is not None:
                    self._db.execute("UPDATE cases SET later = 1 WHERE channel = ? AND thread_ts = ?",
                                     (item["channel"], later_in))
                self._db.commit()
            except BaseException:
                with contextlib.suppress(Exception):
                    self._db.rollback()
                raise
        return added

    def _watch_carry(self, channel: str, ts: str, carried: bool, now: float) -> None:
        if carried:
            self._db.execute(
                "UPDATE watch_queue SET sent_at = ?, sent_kind = 'case', digested_at = ?"
                " WHERE channel = ? AND ts = ? AND sent_at IS NULL", (now, now, channel, ts))
        else:
            self._db.execute(
                "UPDATE watch_queue SET sent_at = NULL, sent_kind = NULL, digested_at = NULL, send_attempts = 0"
                " WHERE channel = ? AND ts = ? AND sent_kind = 'case'", (channel, ts))

    def watch_carry(self, channel: str, ts: str, carried: bool, *, now: float) -> None:
        """A row is either carried by its case (by link only) or left to the digest."""
        with self._lock, self._db:
            self._watch_carry(channel, ts, carried, now)

    def watch_settle(self, ids: list[int], item: dict | None, *, now: float) -> bool:
        """ONE transaction: the queue item (if actionable) and the pending rows' delete.

        The queue is keyed by (channel, ts): a batch settled twice (a crash
        between the triage and this commit) never makes a second item.
        Returns True when a new queue item was written.
        """
        with self._lock:
            try:
                added = False
                if item is not None:
                    added = self._watch_queue_insert(item, now=now)
                    if added and item.get("routed"):
                        # Stage 2 (task #66): the route row is born in the same
                        # transaction as the queue item, so a restart can never
                        # leave an item without its route (or the other way round).
                        self._db.execute(
                            "INSERT OR IGNORE INTO watch_route (channel, ts, thread_ts, route, status,"
                            " missing, text, history, updated_at) VALUES (?, ?, ?, ?, 'new', ?, ?, ?, ?)",
                            (item["channel"], item["ts"], item.get("thread_ts") or item["ts"],
                             item["route"], item.get("missing", ""), item.get("text", ""),
                             json.dumps([{"status": "new", "at": now}]), now))
                self._db.executemany("DELETE FROM watch_pending WHERE id = ?", [(i,) for i in ids])
                self._db.commit()
            except BaseException:
                with contextlib.suppress(Exception):
                    self._db.rollback()
                raise
        return added

    def watch_queue_items(self, *, since: float | None = None, undigested: bool = False) -> list[dict]:
        """Open queue items, oldest first; `undigested` keeps only those no digest carried yet."""
        query = "SELECT channel, ts, who, summary, permalink, route, urgency, created_at FROM watch_queue" \
                " WHERE state = 'open'"
        params: list = []
        if since is not None:
            query += " AND created_at >= ?"
            params.append(since)
        if undigested:
            query += " AND digested_at IS NULL"
        with self._lock:
            rows = self._db.execute(query + " ORDER BY created_at, channel, ts", params).fetchall()
        keys = ("channel", "ts", "who", "summary", "permalink", "route", "urgency", "created_at")
        return [dict(zip(keys, row)) for row in rows]

    def watch_unsent_items(self, *, max_attempts: int) -> list[dict]:
        """Open items no digest delivered yet and not given up, oldest first."""
        keys = ("channel", "ts", "who", "summary", "permalink", "route", "urgency", "created_at",
                "send_attempts", "last_attempt_at")
        with self._lock:
            rows = self._db.execute(
                "SELECT " + ", ".join("q." + k for k in keys) + ", r.bus_issue, r.bus_state, r.bus_pr,"
                " r.status FROM watch_queue q"
                " LEFT JOIN watch_route r ON r.channel = q.channel AND r.ts = q.ts"
                " WHERE q.state = 'open' AND q.sent_at IS NULL AND q.send_attempts < ?"
                " ORDER BY q.created_at, q.channel, q.ts",
                (max_attempts,)).fetchall()
        out = []
        for row in rows:
            item = dict(zip(keys, row[:-4]))
            if row[-1] is not None:
                item["status"] = row[-1]  # stage 2: the digest becomes a status report
            if row[-4] is not None:
                # Stage 3: the orca-bus issue, its state and a draft PR to merge.
                item.update(bus_issue=row[-4], bus_state=row[-3] or "", bus_pr=row[-2] or "")
            out.append(item)
        return out

    def watch_mark_sent(self, keys: list[tuple[str, str]], *, kind: str, now: float) -> None:
        """The durable sent mark: a sent item never goes out again, even after a restart."""
        with self._lock:
            self._db.executemany(
                "UPDATE watch_queue SET sent_at = ?, sent_kind = ?, digested_at = ?"
                " WHERE channel = ? AND ts = ? AND sent_at IS NULL",
                [(now, kind, now, channel, ts) for channel, ts in keys])
            self._db.commit()

    def watch_mark_attempt(self, keys: list[tuple[str, str]], *, now: float) -> None:
        """A failed send: one more attempt, no sent mark."""
        with self._lock:
            self._db.executemany(
                "UPDATE watch_queue SET send_attempts = send_attempts + 1, last_attempt_at = ?"
                " WHERE channel = ? AND ts = ? AND sent_at IS NULL",
                [(now, channel, ts) for channel, ts in keys])
            self._db.commit()

    # --- watch routes (stage 2, task #66) ------------------------------------
    ROUTE_KEYS = ("channel", "ts", "thread_ts", "route", "status", "missing", "text", "answer",
                  "owner_dm", "owner_dm_ts", "history", "updated_at", "bus_issue", "bus_state",
                  "bus_created_at", "bus_asked_at", "bus_pr", "question", "attempts", "next_at", "asks",
                  "retriage", "bus_pending", "bus_retry_n", "bus_retry_at")

    def _route_rows(self, where: str, params: tuple) -> list[dict]:
        cols = ", ".join("r." + k for k in self.ROUTE_KEYS)
        with self._lock:
            rows = self._db.execute(
                f"SELECT {cols}, q.who, q.summary, q.permalink, q.urgency FROM watch_route r"
                " JOIN watch_queue q ON q.channel = r.channel AND q.ts = r.ts"
                f" WHERE {where} ORDER BY r.updated_at, r.channel, r.ts", params).fetchall()
        out = []
        for row in rows:
            item = dict(zip(self.ROUTE_KEYS + ("who", "summary", "permalink", "urgency"), row))
            item["history"] = json.loads(item["history"])
            out.append(item)
        return out

    def route_items(self, *statuses: str) -> list[dict]:
        marks = ", ".join("?" for _ in statuses)
        return self._route_rows(f"r.status IN ({marks})", tuple(statuses))

    def route_item(self, channel: str, ts: str) -> dict | None:
        rows = self._route_rows("r.channel = ? AND r.ts = ?", (channel, ts))
        return rows[0] if rows else None

    def route_by_thread(self, channel: str, thread_ts: str, status: str) -> dict | None:
        rows = self._route_rows("r.channel = ? AND r.thread_ts = ? AND r.status = ?",
                                (channel, thread_ts, status))
        return rows[0] if rows else None

    def route_thread_item(self, channel: str, thread_ts: str) -> dict | None:
        """The newest route row of this staff thread, whatever its status (review #68, B1)."""
        rows = self._route_rows("r.channel = ? AND r.thread_ts = ?", (channel, thread_ts))
        return rows[-1] if rows else None

    def route_owner_questions_since(self, since: float) -> int:
        """Owner-question DMs claimed since `since` (the hourly limit, review #68 p.9)."""
        with self._lock:
            return int(self._db.execute(
                "SELECT COUNT(*) FROM watch_posts WHERE kind = 'owner-question' AND at >= ?",
                (since,)).fetchone()[0])

    def route_by_owner_dm(self, dm_channel: str, dm_ts: str) -> dict | None:
        """The item of an owner-DM thread: the current question, or any earlier one (review #72 p.10)."""
        rows = self._route_rows("r.owner_dm = ? AND r.owner_dm_ts = ?", (dm_channel, dm_ts))
        if rows:
            return rows[0]
        rows = self._route_rows(
            "EXISTS (SELECT 1 FROM watch_owner_threads o WHERE o.dm_channel = ? AND o.dm_ts = ?"
            " AND o.channel = r.channel AND o.ts = r.ts)", (dm_channel, dm_ts))
        return rows[0] if rows else None

    def route_owner_thread(self, dm_channel: str, dm_ts: str, channel: str, ts: str, *, now: float) -> None:
        """Every owner-DM question of an item stays its thread, a repeated question included."""
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO watch_owner_threads (dm_channel, dm_ts, channel, ts, at)"
                             " VALUES (?, ?, ?, ?, ?)", (dm_channel, dm_ts, channel, ts, now))
            self._db.commit()

    def route_set(self, channel: str, ts: str, *, now: float, status: str | None = None,
                  **fields) -> None:
        """Change a route row; a status change is appended to its history with the time."""
        allowed = {"route", "missing", "text", "answer", "owner_dm", "owner_dm_ts", "bus_issue",
                   "bus_state", "bus_created_at", "bus_asked_at", "bus_pr", "question", "attempts",
                   "next_at", "asks", "retriage", "bus_pending", "bus_retry_n", "bus_retry_at"}
        sets, params = ["updated_at = ?"], [now]
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(key)
            sets.append(f"{key} = ?")
            params.append(value)
        with self._lock:
            row = self._db.execute("SELECT status, history FROM watch_route WHERE channel = ? AND ts = ?",
                                   (channel, ts)).fetchone()
            if row is None:
                return
            if status is not None and status != row[0]:
                history = json.loads(row[1])
                history.append({"status": status, "at": now, "from": row[0]})
                sets += ["status = ?", "history = ?"]
                params += [status, json.dumps(history)]
            self._db.execute(f"UPDATE watch_route SET {', '.join(sets)} WHERE channel = ? AND ts = ?",
                             (*params, channel, ts))
            self._db.commit()

    def bus_claim(self, channel: str, ts: str, *, now: float) -> bool:
        """'' -> creating, written BEFORE the gh issue create call: one creator per item."""
        with self._lock:
            fresh = self._db.execute(
                "UPDATE watch_route SET bus_state = 'creating', bus_created_at = ?, updated_at = ?"
                " WHERE channel = ? AND ts = ? AND bus_state = '' AND bus_issue IS NULL",
                (now, now, channel, ts)).rowcount == 1
            self._db.commit()
        return fresh

    def bus_counts(self, channel: str, thread_ts: str, ts: str, *, since: float) -> tuple[int, int]:
        """(bus issues proposed since `since`, other items of this thread with a bus issue)."""
        with self._lock:
            day = self._db.execute(
                "SELECT COUNT(*) FROM watch_route WHERE bus_state != '' AND bus_created_at >= ?",
                (since,)).fetchone()[0]
            thread = self._db.execute(
                "SELECT COUNT(*) FROM watch_route WHERE channel = ? AND thread_ts = ? AND ts != ?"
                " AND bus_state != ''", (channel, thread_ts, ts)).fetchone()[0]
        return int(day), int(thread)

    def bus_items(self, *states: str) -> list[dict]:
        marks = ", ".join("?" for _ in states)
        return self._route_rows(f"r.bus_state IN ({marks})", tuple(states))

    def watch_mark_unsent(self, channel: str, ts: str) -> None:
        """Stage 3: the item goes to the next digest again (approved, or a PR to merge)."""
        with self._lock:
            self._db.execute("UPDATE watch_queue SET sent_at = NULL, sent_kind = NULL, send_attempts = 0,"
                             " last_attempt_at = NULL WHERE channel = ? AND ts = ?", (channel, ts))
            self._db.commit()

    def route_claim_post(self, channel: str, ts: str, kind: str, *, target: str, thread_ts: str,
                         now: float) -> bool:
        """Claim ONE post of this kind for this item before sending it (never twice, restarts too)."""
        with self._lock:
            fresh = self._db.execute(
                "INSERT OR IGNORE INTO watch_posts (channel, ts, kind, target, thread_ts, at)"
                " VALUES (?, ?, ?, ?, ?, ?)", (channel, ts, kind, target, thread_ts, now)).rowcount == 1
            self._db.commit()
        return fresh

    def route_post_claimed(self, channel: str, ts: str, kind: str) -> bool:
        with self._lock:
            row = self._db.execute("SELECT 1 FROM watch_posts WHERE channel = ? AND ts = ? AND kind = ?",
                                   (channel, ts, kind)).fetchone()
        return row is not None

    def route_unclaim_post(self, channel: str, ts: str, kind: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM watch_posts WHERE channel = ? AND ts = ? AND kind = ?",
                             (channel, ts, kind))
            self._db.commit()

    def route_post_counts(self, target: str, thread_ts: str, *, since: float) -> tuple[int, int]:
        """(bot posts in this thread, bot posts in this channel since `since`)."""
        with self._lock:
            thread = self._db.execute("SELECT COUNT(*) FROM watch_posts WHERE target = ? AND thread_ts = ?",
                                      (target, thread_ts)).fetchone()[0]
            hour = self._db.execute("SELECT COUNT(*) FROM watch_posts WHERE target = ? AND at >= ?",
                                    (target, since)).fetchone()[0]
        return int(thread), int(hour)

    def watch_meta_value(self, key: str) -> float | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM watch_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else float(row[0])

    def set_watch_meta(self, key: str, value: float) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO watch_meta (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
            self._db.commit()

    def watch_mark_digested(self, keys: list[tuple[str, str]], *, now: float) -> None:
        with self._lock:
            self._db.executemany(
                "UPDATE watch_queue SET digested_at = ? WHERE channel = ? AND ts = ?",
                [(now, channel, ts) for channel, ts in keys])
            self._db.commit()

    def watch_last_digest(self) -> float | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM watch_meta WHERE key = 'last_digest'").fetchone()
        return None if row is None else float(row[0])

    def set_watch_last_digest(self, *, now: float) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO watch_meta (key, value) VALUES ('last_digest', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (now,))
            self._db.commit()
