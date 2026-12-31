"""H_H listener: one Socket Mode connection, exactly-once handling, capped model use.

Durability order per events_api envelope (r7-A, durable inbox first):
0. an "interactive" envelope (a button click) goes to approvals.py: only a
   click on a proposed points adjustment, decided by CODE, never a model
   turn; it keeps the immediate ack (its handling is idempotent through its
   own store claims, and a human can always click again);
1. the event lands in the local `inbox` table in ONE sqlite transaction —
   no Slack calls, no admission beyond parsing — and only then is the
   Socket Mode envelope acked: the whole pre-ack work is local and fast,
   so the 3 s ack budget is met by construction. A duplicate envelope or
   a catch-up copy is ignored by the event_key PRIMARY KEY or the unique
   (channel, ts, kind) index and still acked. The kind separates the plain
   `message` copy from the `app_mention` copy of one message (r8), so a
   pending plain copy can never swallow the mention; the admission-level
   channel+ts claim keeps the message to one turn. If the INSERT itself
   raises, the envelope is not acked (best effort; the catch-up pass covers
   channels and served threads);
2. a single worker loop (started at startup, so leftovers drain) takes the
   inbox rows oldest first and runs the admission: classify and gate (the
   model sees app_mentions, direct messages, a plain follow-up inside a
   thread the bot already took part in, and a top-level message in an
   intake channel; other plain channel messages are audited, never
   answered), service commands (help/status/ping, answered without the
   model), and for requests the queue row. The inbox row is deleted in the
   SAME transaction that records the outcome; a processing exception
   leaves it with attempts+1, and after 3 attempts it moves to
   failed_requests (counts only, no text);
3. the Slack-facing side (the eyes reaction / text ack, the action notice,
   the service reply, the turn run) happens AFTER that transaction, best
   effort: a crash there costs at most a cosmetic reaction — the request is
   already durable, and a redelivery is a deduped no-op.

The Slack-facing calls sit behind `poster` (slack_ops.Slack in production, a
fake in tests) and the session machinery behind `turn_runner`.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

from tools.hh import classify, commands, prefilter, reply, roles, routing
from tools.hh.catchup import GONE_ERROR_CODES, _error_code, _micro
from tools.hh.routing import admit, default_profile, load_routes, session_authority
from tools.hh.slack_ops import ACK_REACTION, ACK_TEXT, SlackError, unpack_replies

logger = logging.getLogger("hh")

ROUTES_FILE = Path(__file__).resolve().parent / "routes.toml"
LEAD_FILE = Path.home() / ".config" / "hh" / "lead.toml"

# Finding C15: an incoming message is capped before it reaches the queue,
# the cache or the prompt.
MESSAGE_LIMIT = 4000

# The prefilter looks at most this many earlier DM threads for the bot's
# last message; finding none inside the bound keeps the message for the model.
DM_THREAD_LOOKBACK = 5

# The inbox worker wakes on every new row and otherwise re-checks on this
# cadence, so rows left by a processing exception are retried (and dropped
# to failed_requests after their third attempt) without waiting for a new
# envelope.
PROCESSOR_POLL_S = 5.0
HEARTBEAT_INTERVAL_S = 30.0
# Finding R2-1: a heartbeat write that fails is logged at most this often,
# and never stops the processor pass it sits in.
HEARTBEAT_LOG_INTERVAL_S = 60.0

# A processing exception is retried this many times before the row moves to
# failed_requests (no text).
INBOX_MAX_ATTEMPTS = 3
TICKET_RETRY_S = 60.0
# Round 4, review finding 3: main() joins the hh-say serve thread with this
# bound after shutting its socket down, so nothing outlives an early return.
SAYD_JOIN_S = 5.0


class ActionNoticeDeliveryError(SlackError):
    def __init__(self, missing: list[str]):
        super().__init__()
        self.reason = "action-notice:" + ",".join(missing)


class Listener:
    def __init__(self, *, routes, bot_user, owner_id, store, audit, poster, turn_runner, day,
                 approvals=None, now: Callable[[], float] | None = None,
                 sayd_dead: Callable[[], bool] | None = None, watcher=None, gh=None) -> None:
        self.routes = routes
        lead_cfg = routing.lead_settings(routes)
        self._lead_channels = frozenset(lead_cfg["channels"]) if lead_cfg["enabled"] else frozenset()
        self.bot_user = bot_user
        self.owner_id = owner_id
        self.store = store
        self.audit = audit
        self.poster = poster
        self.turn_runner = turn_runner
        self._day = day
        self.approvals = approvals  # approvals.Approvals: button clicks on proposed adjustments
        self._now = now or time.time
        self._sayd_dead = sayd_dead  # round 9: hh-say's "accept thread died" poll
        self.watcher = watcher  # watch.Watcher: observe-only channels (26.11.2026)
        self._gh = gh  # the gh runner of «ход заново»'s PR check (slice 4)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._row_lock = threading.Lock()  # one row processed at a time, loop or catch-up
        self._worker: threading.Thread | None = None
        self._watch_worker: threading.Thread | None = None

    # --- intake: the inbox (r7-A) -------------------------------------------
    def receive(self, event_key: str, event: dict) -> str:
        """ONE local transaction: the envelope lands in the inbox. No Slack calls.

        The whole pre-ack handling of the Socket Mode path. Returns
        "inboxed" (a new row waits for the processor), "duplicate" (the
        event key or the channel+ts+kind index already holds this copy, or
        the event already ended in failed_requests: decided) or "ignored"
        (the event carries no channel/ts to file it under: decided on
        arrival). An exception propagates and the caller must not ack.
        """
        if not event.get("channel") or not event.get("ts"):
            self.audit.record("ignored", event_id=event_key)
            return "ignored"
        if not self.store.inbox_put(
            event_key, event, now=self._now(), kind=self._inbox_kind(event_key, event)
        ):
            self.audit.record("duplicate", event_id=event_key, key="inbox")
            return "duplicate"
        return "inboxed"

    def _inbox_kind(self, event_key: str, event: dict) -> str:
        """The inbox dedup kind of a copy: `mention` or `plain` (r8).

        A live app_mention envelope is a `mention`; a live plain `message`
        copy is a `plain` row even when its text carries the tag - the two
        copies of one mentioned message must not share a row. A catch-up
        copy (the `catchup:` key) is rebuilt as a plain message event, so
        it is classified by its text: a history/replies record that
        mentions the bot dedups against the live mention copy, never
        against a pending plain row that would swallow it.
        """
        if event.get("type") == "app_mention":
            return "mention"
        if event_key.startswith("catchup:"):
            text = event.get("text")
            if isinstance(text, str) and self.bot_user and f"<@{self.bot_user}>" in text:
                return "mention"
        return "plain"

    def handle_envelope(self, event_key: str, event: dict) -> str:
        """File the message through the inbox and process it synchronously.

        The catch-up (and test) entry point: the row is submitted exactly
        like a live envelope, then rows are processed oldest-first until
        this one is decided. "duplicate" also covers the rare case where the
        worker loop decided the row concurrently. "retrying" means an older
        row keeps failing and holds this one back: the message is durable in
        the inbox and not settled for the caller (the catch-up watermark
        stays), exactly like a raised admission in the old flow.
        """
        status = self.receive(event_key, event)
        if status == "duplicate" and self.store.inbox_pending(
            event.get("channel") or "", event.get("ts") or ""
        ):
            # r8: the duplicate names a row that is still PENDING (filed by
            # an earlier listener life, or held behind an older row): that is
            # not settled for this caller. Answering "retrying" keeps the
            # catch-up cursor/watermark where it is, so it can never advance
            # past a request whose turn has not run yet - the live admission
            # would otherwise treat that row as older than the trigger and
            # drop it.
            return "retrying"
        if status != "inboxed":
            return status
        while True:
            done = self.process_one()
            if done is None:
                return "duplicate"
            if done[0] == event_key:
                return done[1]
            if done[1] == "retrying":
                return "retrying"

    def process_one(self) -> tuple[str, str] | None:
        """Take the oldest inbox row to a durable outcome; (event_key, decision) or None.

        The admission may call Slack (thread lookups) and run the turn; the
        inbox row is removed only inside the transaction that records the
        outcome, so a crash before that leaves the row pending and a
        restart processes it exactly once more.
        """
        with self._row_lock:
            row = self.store.inbox_next()
            if row is None:
                return None
            event_key, event, attempts = row
            return event_key, self._process_row(event_key, event, attempts)

    def _process_row(self, event_key: str, event: dict, attempts: int) -> str:
        """One row through admission; exceptions never kill the worker."""
        try:
            status, finish = self._decide(event_key, event, attempts)
        except Exception as exc:  # noqa: BLE001 - the row is retried, the loop survives
            from tools.hh.safelog import log_exc

            log_exc(logger, "inbox processing", exc)
            reason = exc.reason if isinstance(exc, ActionNoticeDeliveryError) else "inbox-processing"
            dropped = self.store.inbox_fail(
                event_key, self._best_effort_profile(event), reason=reason,
                max_attempts=INBOX_MAX_ATTEMPTS, now=self._day(),
            )
            self.audit.record("inbox-failed" if dropped else "inbox-retry", event_id=event_key)
            return "failed" if dropped else "retrying"
        if finish is not None:
            try:
                finish()  # the request is already durable; this is best effort
            except Exception as exc:  # noqa: BLE001
                from tools.hh.safelog import log_exc

                log_exc(logger, "inbox post-commit work", exc)
        return status

    def _best_effort_profile(self, event: dict) -> str:
        """The profile a failed row most plausibly belonged to, for failed_requests.

        r8: a row from a thread in a channel outside the route map gets the
        same resolution _decide would have given it - the thread's recorded
        profile, else the routes' default - so its failure lands under the
        profile whose `status` must show it, never under "unknown"
        (review r8.3: an UNREGISTERED thread failing its own lookup
        resolution would otherwise be invisible everywhere).
        """
        try:
            admitted = admit(event, self.bot_user, self.routes)
            if admitted is not None:
                if admitted[0]:
                    return admitted[0]
                thread_ts = event.get("thread_ts")
                if thread_ts:
                    inherited = self.store.thread_profile(event.get("channel") or "", thread_ts)
                    if inherited:
                        return inherited
                return default_profile(self.routes)
        except Exception:  # noqa: BLE001, S110 - diagnostics only, the fallback profile is enough
            pass
        # The routes' default never touches the store, so it is reachable
        # even when the profile reads themselves failed (review r8.3).
        return default_profile(self.routes)

    def start_processor(self) -> None:
        """Start the single worker loop; the first pass drains leftovers."""
        self._stop.clear()
        self._worker = threading.Thread(target=self._processor_loop, name="hh-inbox", daemon=True)
        self._worker.start()
        if self.watcher is not None:
            self._watch_worker = threading.Thread(target=self._watch_loop, name="hh-watch", daemon=True)
            self._watch_worker.start()

    def _watch_loop(self) -> None:
        """Watch triage + owner digest, apart from the inbox worker (review #68).

        Each triage call is bounded by watch.TRIAGE_TIMEOUT_S and the day's
        `[watch.limits] triage_per_day`; a slow or failing call delays only
        the next triage pass, never a DM, a mention or an intake turn.
        """
        from tools.hh.safelog import log_exc

        while not self._stop.is_set():
            try:
                self.watcher.run_due()  # triage + optional digest; never a Slack reply
            except Exception as exc:  # noqa: BLE001 - the loop must go on
                log_exc(logger, "watch triage", exc)
            self._stop.wait(PROCESSOR_POLL_S)

    def stop_processor(self, timeout: float = 5.0) -> None:
        """Stop the loop cleanly; a turn still running may outlive the join.

        That loses nothing: the outcome transactions are the durability
        point, and whatever they did not commit is back in the inbox for the
        next start. The bounded join is reported when it is not enough
        (round 3 D): a caller returning from an early exit then knows a
        worker is still draining.
        """
        self._stop.set()
        self._wake.set()
        if self._worker is not None:
            worker, self._worker = self._worker, None
            worker.join(timeout)
            if worker.is_alive():
                logger.warning("hh-inbox worker still alive after a %.0fs join", timeout)
        if self._watch_worker is not None:
            watch_worker, self._watch_worker = self._watch_worker, None
            watch_worker.join(timeout)
            if watch_worker.is_alive():
                logger.warning("hh-watch worker still alive after a %.0fs join", timeout)

    def wake(self) -> None:
        """Nudge the worker loop (a no-op when the loop is not running)."""
        self._wake.set()

    def _processor_loop(self) -> None:
        from tools.hh.safelog import log_exc

        last_beat = None
        last_beat_log = None

        def hh_say_dead() -> bool:
            # Round 9, review finding 1: hh-say's accept thread can die while
            # the listener lives on; a fresh heartbeat would then cover the
            # dead endpoint and the watchdog would never notice.
            return self._sayd_dead is not None and self._sayd_dead()

        def beat() -> None:
            nonlocal last_beat, last_beat_log
            if hh_say_dead():
                return  # a dead hh-say must look stale to the watchdog
            now = self._now()
            if last_beat is not None and 0 <= now - last_beat < HEARTBEAT_INTERVAL_S:
                return
            try:
                # Best effort (finding R2-1): a denied or failed heartbeat
                # write is logged and throttled, never a reason to skip the
                # processor pass - the queued turns must keep running.
                self.store.record_heartbeat(now=now)
            except Exception as exc:  # noqa: BLE001 - the loop must go on
                if last_beat_log is None or now - last_beat_log >= HEARTBEAT_LOG_INTERVAL_S:
                    log_exc(logger, "heartbeat", exc)
                    last_beat_log = now
                return
            last_beat = now

        while not self._stop.is_set():
            if hh_say_dead():
                logger.error("hh-say is dead: the inbox worker stops so the stale beat reaches the watchdog")
                return
            try:
                beat()
                for profile in self.store.queued_profiles():
                    self.turn_runner(profile)
                    beat()
                # Watch triage runs in its own thread (hh-watch, review #68):
                # DMs, mentions and intake never wait for a triage call.
                while True:
                    beat()
                    done = self.process_one()
                    if done is None:
                        break  # drained
                    if done[1] == "retrying":
                        # The oldest row failed again: give it the poll
                        # interval to recover instead of burning its three
                        # attempts in one tight loop.
                        break
            except Exception as exc:  # noqa: BLE001 - never kill the worker thread
                log_exc(logger, "inbox worker", exc)
            self._wake.wait(PROCESSOR_POLL_S)
            self._wake.clear()

    def handle_interactive(self, envelope_id: str, payload: object) -> str:
        """A Socket Mode "interactive" envelope: only a proposal button click, decided by code."""
        if self.approvals is None:
            self.audit.record("ignored", event_id=envelope_id, source="interactive")
            return "ignored"
        return self.approvals.handle_action(payload, envelope_id)

    def _decide(self, event_key: str, event: dict, retry_attempt: int = 0) -> tuple[str, Callable[[], None] | None]:
        """The admission phase: reads, thread lookups, the outcome transaction.

        Returns the status plus the after-commit work (None for every
        decision but "queued"). Every terminal path removes the inbox row in
        the SAME transaction that records its outcome, so the row can
        never outlive its own decision (r7-A)."""
        if event.get("type") == "message" and self._inbox_kind(event_key, event) == "mention":
            event = dict(event, type="app_mention")
        work_control = self._work_runs_control(event_key, event, retry_attempt)
        if work_control is not None:
            return work_control
        if self.watcher is not None and self.watcher.owner_reply(event_key, event):
            # Stage 2 (task #66): the owner answered an owner-question DM in its
            # thread; the answer goes to the staff thread, no model turn.
            return "watch-owner-answer", None
        admitted = admit(event, self.bot_user, self.routes)
        if admitted is None:
            self.store.finish_inbox(event_key)
            self.audit.record("ignored", event_id=event_key)
            return "ignored", None
        profile, authority = admitted
        channel, ts = event["channel"], event["ts"]
        thread_ts = event.get("thread_ts") or ts
        owned = channel in self._lead_channels and routing.lead_takes(self.store, self.routes, channel, thread_ts)
        # #1248: a thread handed off while its case is open — a staff word
        # there belongs to that task, not to a fresh intake turn (checked
        # again inside the claim transaction; "gone" falls back to this path).
        case_word = (not owned and ts != thread_ts
                     and routing.lead_case_open(self.store, self.routes, channel, thread_ts))
        if not owned and self.watcher is not None:
            # Review #68 (B1): a thread with a route row belongs to the router,
            # before the bot-thread gate - the route's own posts are in it.
            routed = self.watcher.route_thread(event_key, event)
            if routed is not None:
                return routed, None
        # Token economy: the model runs for mentions, DMs, and a plain
        # follow-up in a thread the bot already took part
        # in. Nothing is claimed before this gate, so the plain copy of a
        # mention cannot swallow the mention itself.
        reaches = owned or self._reaches_model(event, channel)
        if (reaches and event.get("channel_type") != "im"
                and not (owned and self._lead_asked(channel, thread_ts, ts))
                and (event.get("thread_ts") or ts) != ts
                and roles.addresses_someone_else(event.get("text"), self.bot_user)):
            # «@Светлана, посмотри» in a thread the bot serves is for her:
            # no turn, no watch triage, no reaction.
            self.store.finish_inbox(event_key)
            self.audit.record("not-model", event_id=event_key)
            return "not-model", None
        if not reaches and self.watcher is not None and self.watcher.applies(event):
            # Watch mode (26.11.2026): observe only. The code classifier
            # decides; a candidate waits for its triage batch. Nothing is
            # posted to Slack from here - no reply, no reaction, no ack.
            return self.watcher.admit(event_key, event), None
        if not profile:
            if not reaches:
                self.store.finish_inbox(event_key)
                self.audit.record("ignored", event_id=event_key)
                return "ignored", None
            profile = self.store.thread_profile(channel, event.get("thread_ts") or "") or default_profile(self.routes)
        elif not reaches:
            if self.store.message_claimed(channel, ts):
                self.store.finish_inbox(event_key)
                self.audit.record("duplicate", event_id=event_key, retry_attempt=retry_attempt, key="channel+ts")
                return "duplicate", None
            self.store.finish_inbox(event_key)
            self.audit.record("not-model", event_id=event_key)
            return "not-model", None
        text = reply.clip(event.get("text") or "", MESSAGE_LIMIT)

        # No-auto (owner decisions 30.10.2026): nothing is ever executed
        # because of «да», 👍 or any approval. Authority never comes from
        # text: any message from a task author — a bare «да», «ОК» included
        # (round 2) — is their own ask and runs a normal turn with their own
        # authority. A limited author's bare approval word carries no
        # request, so it starts no turn and the model never sees it. The
        # leading <@bot> tag of an app_mention is part of the envelope, not
        # of the message content.
        content = roles.strip_leading_mention(text, self.bot_user)
        if authority != "task" and roles.is_bare_approval(content):
            self.store.finish_inbox(event_key)
            self.audit.record("bare-approval", event_id=event_key, authority=authority)
            return "ignored", None

        in_intake = roles.is_intake_toplevel(channel, self.routes)
        # Investigate intake requests even when staff ask for a points change.
        if not in_intake and authority != "task" and roles.asks_for_action(content):
            # Keep the inbox row pending until the handoff is delivered.
            if not self.store.message_claimed(channel, ts):
                self._post_action_notice(channel, ts, thread_ts, event_key, profile)
            existed = self.store.claim_and_finish_inbox(event_key, channel, ts, now=self._day())
            if existed is not None:
                self.audit.record("duplicate", event_id=event_key, retry_attempt=retry_attempt, key=existed)
                return "duplicate", None
            self.audit.record("action-notice", event_id=event_key, channel=channel, thread_ts=thread_ts)
            return "action-notice", None

        service = commands.match_service(text)
        if service:
            # The service decision is durable BEFORE the reply is posted
            # (r7-A): both claims and the inbox delete land in one
            # transaction, so a redelivery or the plain copy of the same
            # message can never post it twice. The reply itself is best
            # effort: a failure is audited, not retried — the answer is a
            # local status line, and the catch-up pass covers the channels.
            existed = self.store.claim_and_finish_inbox(event_key, channel, ts, now=self._day())
            if existed is not None:
                self.audit.record("duplicate", event_id=event_key, retry_attempt=retry_attempt, key=existed)
                return "duplicate", None
            session, _turns = self.store.day_status(profile, self._day(), authority=session_authority(authority, event["user"]))
            self._post_guarded(
                channel, thread_ts,
                commands.service_reply(
                    service, session=session, queue=self.store.queue_length(profile),
                    failed=self.store.failed_request_count(profile),
                    work_runs_stopped=self.store.work_runs_stopped(),
                ),
                profile, trigger_ts=ts,
            )
            self.audit.record("service", event_id=event_key, profile=profile, authority=authority, command=service)
            return "service", None

        # Small-talk prefilter (owner decision 26.11.2026): a bare «спасибо»,
        # «ок», 👍 … starts no model turn. Fails open: a broken list, a
        # Slack error while checking the thread, a file, «да»/«нет», a task
        # author's bare approval or a pending question all reach the model.
        # Nothing is claimed: a later copy of the message gets the same
        # decision, and no reaction is posted (no answer will follow).
        confirmation = authority == "task" and prefilter.may_confirm(content)
        if not confirmation and self._prefilter_skips(event, content, channel, thread_ts):
            self.store.finish_inbox(event_key)
            self.audit.record("prefiltered", event_id=event_key, profile=profile, authority=authority)
            return "prefiltered", None

        if case_word:
            outcome = self.store.claim_case_word(event_key, channel, ts, thread_ts, seen_at=self._day(),
                                                 now=self._now())
            if outcome in ("word-created", "word-touched"):
                self.audit.record("case-word", event_id=event_key, channel=channel, thread_ts=thread_ts,
                                  authority=authority)
                if outcome != "word-created":
                    return "case-word", None  # the series already has its ack

                def acknowledge_word() -> None:
                    # After the outcome transaction: the word and the ack it is owed are
                    # durable, so the case loop repeats an ack Slack refused.
                    from tools.hh import cases

                    if not cases.acknowledge_word(self.store, self.poster, channel, thread_ts, ts, now=self._now()):
                        self.audit.record("ack-failed", event_id=event_key, authority=authority)

                return "case-word", acknowledge_word
            if outcome is not None and outcome != "gone":
                self.audit.record("duplicate", event_id=event_key, retry_attempt=retry_attempt, key=outcome)
                return "duplicate", None
            # "gone": the handoff state ended between the check and the claim —
            # the ordinary admission below decides this message.

        # ONE transaction (r7-A): the event claim, the channel+ts claim, the
        # queue row, the inbox delete — and the immutable admission
        # provenance row (PR-1a) — together or not at all. Everything above
        # this line only reads (or posts one best-effort reply), so a crash
        # here leaves the row pending in the inbox and the restart processes
        # it exactly once more — never a claim without its queue row, never a
        # queued request still marked pending.
        payload = {
            "event_id": event_key,
            "channel": channel,
            "thread_ts": thread_ts,
            "user": event["user"],
            "ts": event["ts"],
            "text": text,
            "profile": profile,
            "authority": authority,
            "investigate": in_intake,
            "ack_ts": None,  # set once the ack is posted: the queue row comes first
            # Batching (26.11.2026): the turn runner holds a row whose `hold`
            # is true until its batch window closes; the key names the batch
            # (one author in one thread, or one author's top-level DMs).
            "queued_at": self._now(),
            "batch_key": self._batch_key(event, channel, thread_ts),
            "hold": self._may_hold(event, channel, thread_ts, authority, confirmation),
            # DMs and mentions carry their own window (0 = at once, review #68).
            "window_s": self._hold_window(event),
        }
        # The immutable attribution of THIS admission, from verified metadata
        # and code only: the connector markers are presence flags (an admitted
        # event carries none — connector posts are ignored before triage —
        # so a later gate can re-prove it), the role comes from roles.role_of
        # and the class from the deterministic classifier (never the model).
        provenance = {
            "user": event["user"],
            "role": roles.role_of(event, self.routes).value,
            "subtype": event.get("subtype"),
            # R2-4: the class comes from the FULL original event text — a
            # money marker past MESSAGE_LIMIT must survive the model-side
            # clip; provenance stores only the class, never the text.
            "cls": classify.classify(event.get("text") or ""),
            "has_bot_id": int("bot_id" in event),
            "has_app_id": int("app_id" in event),
            "has_bot_profile": int("bot_profile" in event),
            "event_id": event_key,
        }
        if event["type"] == "app_mention" and thread_ts != ts and not owned:
            # The mention qualifies either way; preserve an earlier bot trigger if found.
            self._bot_in_thread(channel, thread_ts, ts, mention=True)
        activity = None
        if channel in self._lead_channels and (message_ts := _micro(ts)) is not None and _micro(thread_ts) is not None:
            activity = (message_ts, classify.CLASSES.index(provenance["cls"]), payload["queued_at"])
        existed = self.store.enqueue_and_finish_inbox(
            event_key, channel, ts, profile, payload, now=self._day(), provenance=provenance, lead_activity=activity,
        )
        if existed in ("lead-created", "lead-touched"):
            def acknowledge_lead() -> None:
                try:
                    self.poster.add_reaction(channel, ts, ACK_REACTION)
                except SlackError:
                    self.audit.record("ack-failed", event_id=event_key, profile=profile, authority=authority)

            return "queued", acknowledge_lead if existed == "lead-created" else None
        if existed == "provenance":
            self.audit.record("refused", event_id=event_key, reason="provenance")
            return "refused", None
        if existed is not None:
            self.audit.record("duplicate", event_id=event_key, retry_attempt=retry_attempt, key=existed)
            return "duplicate", None

        def finish() -> None:
            # The Slack side and the turn run happen after the outcome
            # transaction (r7-A): the request is already durable and out of
            # the inbox, and a crash in here costs at most a cosmetic
            # reaction — the turn runs from the queue.

            # The ack is sent AFTER the row is queued: a failed ack is
            # audited and stays cosmetic, the request is already durable. The
            # claims in the outcome transaction are the dedupe, so a retry of
            # the same message never reaches this code twice.
            ack = self._ack(channel, event["ts"], thread_ts, event_key, profile, authority)
            if ack is not None and ack[1]:
                self.store.set_ack_ts(event_key, ack[1])
            self.audit.record("routed", event_id=event_key, profile=profile, authority=authority)
            self.turn_runner(profile)

        return "queued", finish

    def _work_runs_control(self, event_key: str, event: dict,
                           retry_attempt: int) -> tuple[str, None] | None:
        """Owner/Svetlana DM controls (no model, no watcher): «ходы стоп» /
        «ходы пуск», and slice 4's «ход заново <id>» — same parsing and
        admission checks (DM, not a thread, extended role, inbox dedupe)."""
        if event.get("type") != "message":
            return None
        user = event.get("user")
        # Verified provenance, not the bare user id (review 4): an app/bot
        # post or a non-human subtype carrying the owner's id is IGNORED by
        # roles.role_of and never toggles the valve.
        if roles.role_of(event, self.routes) is not roles.Role.EXTENDED:
            return None
        channel, ts = event.get("channel") or "", event.get("ts") or ""
        thread_ts = event.get("thread_ts")
        if thread_ts and thread_ts != ts:
            return None
        if event.get("channel_type") != "im" and not channel.startswith("D"):
            return None
        text = event.get("text") or ""
        kind = commands.match_work_control(text)
        if kind is not None:
            stopped = kind == "stop"
            from tools.hh import workrun

            # ONE transaction (review 3 + slice 4 review 1): the valve, its
            # control log row, the breaker-streak reset, the dedup claims and
            # the inbox delete land together — a locked db rolls the whole
            # command back, the inbox row stays pending and the retry applies
            # it exactly once.
            existed = self.store.apply_work_runs_control(
                event_key, channel, ts, stopped=stopped, user_id=str(user),
                now=self._now(), seen_at=self._day(),
                reset_breaker_key=workrun.BREAKER_STREAK_KEY,
            )
            if existed is not None:
                self.audit.record("duplicate", event_id=event_key, retry_attempt=retry_attempt,
                                  key=existed)
                return "duplicate", None
            self._post_guarded(channel, ts, commands.work_control_reply(kind), "general",
                               trigger_ts=ts)
            self.audit.record("work-runs-control", event_id=event_key, user=user, stopped=stopped)
            return "work-runs-control", None
        item_id = commands.match_work_retry(text)
        if item_id is None:
            return None
        reply, detail, existed = self._work_item_retry(event_key, channel, ts, item_id)
        if existed is not None:
            self.audit.record("duplicate", event_id=event_key, retry_attempt=retry_attempt,
                              key=existed)
            return "duplicate", None
        self._post_guarded(channel, ts, reply, "general", trigger_ts=ts)
        self.audit.record("work-item-retry", event_id=event_key, user=user,
                          item=item_id, result=detail)
        return "work-item-retry", None

    def _work_item_retry(self, event_key: str, channel: str, ts: str,
                         item_id: int) -> tuple[str, str, str | None]:
        """Slice 4: `ход заново <id>` — a terminal no-change/cancelled/
        failed/refused item back to queued with the full attempt/built
        reset, ONLY when GitHub shows no PR for its branch (the branch was
        never published). Returns (reply text, audit detail, duplicate key)."""
        from tools.hh import workrun

        row = self.store.work_item_by_id(item_id)
        pre_detail: str | None = None
        if row is None:
            pre_detail = "missing"
        elif row["state"] not in ("no-change", "cancelled", "failed", "refused"):
            pre_detail = "state"
        else:
            branch = row["branch"] or workrun.work_branch(item_id)
            has_pr = workrun.pr_exists(self._gh, row["repo"], branch)
            if has_pr is None:
                pre_detail = "gh"
            elif has_pr:
                pre_detail = "pr"
        existed, outcome = self.store.apply_work_item_retry(
            event_key, channel, ts, item_id,
            do_requeue=pre_detail is None,
            now=self._now(), seen_at=self._day(),
        )
        if existed is not None:
            return "", "duplicate", existed
        detail = pre_detail if pre_detail is not None else outcome
        replies = {
            "missing": commands.WORK_RETRY_MISSING_REPLY,
            "state": commands.WORK_RETRY_STATE_REPLY,
            "gh": commands.WORK_RETRY_GH_REPLY,
            "pr": commands.WORK_RETRY_PR_REPLY,
            "queued": commands.WORK_RETRY_OK_REPLY,
        }
        return replies[detail].format(id=item_id), detail, None

    def _reaches_model(self, event: dict, channel: str) -> bool:
        """Mentions and DMs as before; a plain allowed follow-up only in a bot thread.

        A top-level message (no thread_ts, or thread_ts == ts) in an intake
        channel (roles.is_intake_toplevel) also reaches the model with the
        author's normal authority — every staff complaint in the intake
        channel becomes a request, no @H_H mention needed (20.11.2026).
        """
        if event.get("type") == "app_mention" or event.get("channel_type") == "im":
            return True
        thread_ts = event.get("thread_ts") or ""
        if thread_ts and thread_ts != event.get("ts"):
            return self._bot_in_thread(channel, thread_ts, event.get("ts"))
        return roles.is_intake_toplevel(channel, self.routes)

    # --- small-talk prefilter and batching (26.11.2026) ----------------------
    def _prefilter_skips(self, event: dict, content: str, channel: str, thread_ts: str) -> bool:
        """True when the message is only small talk and nothing waits for its answer.

        Fails open: any doubt (no rules, a file, a non-ack word, a Slack
        error while reading the thread) keeps the message for the model.
        """
        rules = prefilter.ack_rules(self.routes)
        if rules is None or prefilter.has_files(event) or not prefilter.is_ack(content, rules):
            return False
        try:
            return not self._thread_awaits_answer(event, channel, thread_ts)
        except Exception as exc:  # noqa: BLE001 - doubt means the model sees it
            from tools.hh.safelog import log_exc

            log_exc(logger, "prefilter thread check", exc)
            return False

    def _thread_awaits_answer(self, event: dict, channel: str, thread_ts: str) -> bool:
        """The bot's last message here was a question or the action notice,
        or a points-adjustment proposal waits for its button.

        A reply looks at its own thread; a top-level DM looks at the newest
        thread the bot knows in that DM (the bot answers DMs in threads, so
        its question sits there). A new top-level channel message opens a
        thread nobody asked anything in yet.
        """
        ts = event["ts"]
        if thread_ts != ts:
            return self._awaits_in(channel, thread_ts, ts) is True
        if event.get("channel_type") != "im":
            return False
        # A DM: the newest earlier thread WITH a bot message decides (a
        # batched DM's later messages are threads the bot never answered
        # in). Bounded; the walk not finding one inside the bound is doubt,
        # and doubt keeps the message for the model.
        for thread in self.store.latest_threads(channel, before_ts=ts, limit=DM_THREAD_LOOKBACK):
            verdict = self._awaits_in(channel, thread, ts)
            if verdict is not None:
                return verdict
        return bool(self.store.latest_threads(channel, before_ts=ts, limit=DM_THREAD_LOOKBACK + 1)[
            DM_THREAD_LOOKBACK:])

    def _awaits_in(self, channel: str, thread: str, ts: str) -> bool | None:
        """True/False for a thread with a bot message (or a pending proposal), None without one.

        The cardinal-action notice counts wherever it sits in the thread:
        the read-only turn answers right after it, so it is rarely the last
        bot message while the request is still open.
        """
        if self.store.pending_adjust_proposals(channel, thread):
            return True
        if routing.lead_awaits_answer(self.store.lead_run(channel, thread)):  # its words need no "?"
            return self._lead_asked(channel, thread, ts)
        texts = self._bot_texts(channel, thread)
        if not texts:
            return None
        if any(roles.ACTION_NOTICE_MARK in text for text in texts):
            return True
        return "?" in texts[-1]

    def _lead_asked(self, channel: str, thread: str, ts: str) -> bool:
        """The lead waits for an answer, and this message came after its question: catch-up brings older ones again."""
        row = self.store.lead_run(channel, thread)
        if not routing.lead_awaits_answer(row):
            return False
        try:
            asked = [message.get("ts") for message in self._bot_messages(channel, thread)
                     if routing.lead_wrote(row, message)]
        except SlackError:
            return True  # doubt means the model sees it
        return not asked or float(asked[-1]) < float(ts)

    def _bot_texts(self, channel: str, thread_ts: str) -> list[str]:
        return [text if isinstance(text := message.get("text"), str) else ""
                for message in self._bot_messages(channel, thread_ts)]

    def _bot_messages(self, channel: str, thread_ts: str) -> list[dict]:
        """The bot's own messages in the thread, oldest first (SlackError propagates)."""
        found: list[dict] = []
        cursor = None
        seen: set[str] = set()
        for _ in range(20):
            messages, cursor = unpack_replies(self.poster.replies(channel, thread_ts, 200, cursor))
            for message in messages:
                if isinstance(message, dict) and message.get("user") == self.bot_user:
                    found.append(message)
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
        return found

    def _hold_window(self, event: dict) -> float:
        """The batch window of this message: DMs and @H_H mentions have their own.

        `[batch] dm_window_s` / `mention_window_s` (default 0: the turn runs at
        once, as before batching); window_s stays for bot threads in working
        channels and [intake]. Batching off = 0 for everything.
        """
        window, _max_wait = prefilter.batch_settings(self.routes)
        if window <= 0:
            return 0.0
        dm_window, mention_window = prefilter.kind_windows(self.routes)
        if event.get("type") == "app_mention":
            return mention_window
        if event.get("channel_type") == "im":
            return dm_window
        return window

    def _batch_key(self, event: dict, channel: str, thread_ts: str) -> str:
        """One author in one thread; a DM's top-level messages share one batch."""
        user = event["user"]
        if event.get("channel_type") == "im" and thread_ts == event["ts"] \
                and self._hold_window(event) > 0:
            return f"im:{channel}:{user}"
        return f"thread:{channel}:{thread_ts}:{user}"

    def _may_hold(self, event: dict, channel: str, thread_ts: str, authority: str,
                  confirmation: bool) -> bool:
        """May the turn runner hold this row for a batch?

        Never with batching off, for an owner/Svetlana confirmation word,
        in a thread where a points proposal waits for its button, or for a
        task author's reply in a thread that carries the cardinal-action
        notice (that reply answers the request). Any error: no hold.
        """
        if self._hold_window(event) <= 0 or confirmation:
            return False
        try:
            if self.store.pending_adjust_proposals(channel, thread_ts):
                return False
            if authority == "task" and thread_ts != event["ts"] and any(
                roles.ACTION_NOTICE_MARK in text for text in self._bot_texts(channel, thread_ts)
            ):
                return False
        except Exception as exc:  # noqa: BLE001 - doubt means no delay
            from tools.hh.safelog import log_exc

            log_exc(logger, "batch hold check", exc)
            return False
        return True

    def _bot_in_thread(self, channel: str, thread_ts: str, trigger_ts: str | None = None,
                       *, mention: bool = False) -> bool:
        """The bot already took part in this thread: the store record first.

        A thread the store does not know yet (predating the record) is checked
        against conversations.replies: any message from the bot's own user id
        proves participation, and the thread is then remembered to keep the
        check cheap. The earliest bot message marks the trigger; the reply
        cursor starts at the current reply so catch-up skips old history.

        r8: a SERVED thread applies the same rule live as catch-up does - a
        plain reply is a request only if its ts is NOT OLDER than the
        thread's trigger: a late delivery of a strictly older reply was
        already covered (or deliberately skipped) and never becomes a
        second request. The comparison reads the IMMUTABLE trigger
        (trigger_ts, r8 review), never the moving reply_cursor: a catch-up
        walk that advances its bookmark must not change what the live path
        admits, or a row filed before the advance (a pending live copy,
        e.g. a connector reply that history never files) would be
        dropped as "older than the cursor". The trigger itself counts (the
        walk registers the thread with THIS message as the trigger before
        the row is decided, so a crash between the two must not make the
        row look older than its own trigger on the retry). And a Slack
        failure of the replies walk is no longer a decision: only the
        gone-thread codes are (the thread is gone for good, not a bot
        thread); every other error RAISES, so the inbox row keeps its place
        with attempts+1 and the existing retry / failed_requests path
        applies.
        """
        trigger = self.store.thread_trigger(channel, thread_ts) \
            or self.store.thread_reply_cursor(channel, thread_ts)
        if trigger is not None:
            trigger_micros = _micro(trigger)
            ts_micros = _micro(trigger_ts)
            return not (trigger_micros is not None and ts_micros is not None and ts_micros < trigger_micros)
        cursor = None
        seen: set[str] = set()
        try:
            for _ in range(20):
                messages, cursor = unpack_replies(self.poster.replies(channel, thread_ts, 200, cursor))
                # conversations.replies pages are chronological, oldest first.
                for message in messages:
                    if isinstance(message, dict) and message.get("user") == self.bot_user:
                        joined = _micro(message.get("ts"))
                        if joined is not None:
                            self.store.remember_thread(channel, thread_ts, trigger_ts=message["ts"],
                                                       reply_cursor=trigger_ts)
                            current = _micro(trigger_ts)
                            return current is None or current >= joined
                if not cursor or cursor in seen:
                    return False
                seen.add(cursor)
        except SlackError as exc:
            if mention:
                logger.warning("Mention history unavailable; using mention timestamp as trigger")
                return False
            if _error_code(exc) in GONE_ERROR_CODES:
                return False
            raise
        return False

    def _post_action_notice(self, channel: str, message_ts: str, thread_ts: str,
                            event_id: str, profile: str) -> None:
        """Only the approver gets the private notice (owner decision 17.12.2026:
        the owner is never DM'd); staff see one plain line."""
        text = roles.action_notice_text(self.routes, channel, message_ts)
        delivered = self.store.handoff_deliveries(event_id)
        missing = []
        recipients = roles.action_recipients(self.routes)
        if not recipients:
            missing.append("approver")  # no safe recipient: never DM the owner
        for recipient in recipients:
            if recipient in delivered:
                continue
            try:
                self.poster.post(self.poster.open_dm(recipient), text)
            except SlackError:
                missing.append("approver")
            else:
                delivered.add(recipient)
                self.store.record_handoff_deliveries(event_id, delivered)
        if not missing and "staff" not in delivered:
            try:
                self.poster.post_thread(channel, thread_ts, roles.ACTION_STAFF_TEXT)
            except SlackError:
                missing.append("staff")
            else:
                delivered.add("staff")
                self.store.record_handoff_deliveries(event_id, delivered)
        if missing:
            self.audit.record("notice-failed", event_id=event_id, channel=channel, thread_ts=thread_ts,
                              ts=message_ts, missing=missing)
            raise ActionNoticeDeliveryError(missing)
        self.store.remember_thread(channel, thread_ts, profile, trigger_ts=message_ts)

    def _ack(self, channel: str, trigger_ts: str, thread_ts: str, event_id: str, profile: str, authority: str) -> tuple[bool, str | None] | None:
        """An eyes reaction on the trigger; the text ack only as fallback.

        The reaction needs reactions:write; where that scope is missing the
        old text ack keeps working - and keeps its ts so the runner can
        update it in place. A None result means both forms failed: the
        failure is audited and stays cosmetic, the request is already
        queued by the transaction that ran before this call.
        """
        try:
            self.poster.add_reaction(channel, trigger_ts, ACK_REACTION)
            return True, None
        except SlackError:
            pass
        try:
            ack_ts = self.poster.post_thread(channel, thread_ts, ACK_TEXT)
        except SlackError:
            self.audit.record("ack-failed", event_id=event_id, profile=profile, authority=authority)
            return None
        return True, ack_ts

    def _post_guarded(self, channel: str, thread_ts: str, text: str, profile: str,
                      trigger_ts: str | None = None) -> bool:
        """Post a service reply; False when Slack refused it (r7-A).

        The decision is already durable when this runs, so a False is only
        audited: the answer (a local status line) is not retried, and the
        kept claims make every later copy of the message a duplicate.
        The service command's ts registers the thread's reply cursor
        (r7-B): the bot joined at that message, replies before it were
        never addressed to it.
        """
        try:
            self.poster.post_thread(channel, thread_ts, text)
        except SlackError:
            self.audit.record("post-failed", channel=channel, thread_ts=thread_ts)
            return False
        self.store.remember_thread(channel, thread_ts, profile, trigger_ts=trigger_ts)
        return True


def on_envelope(eng, client, envelope) -> None:
    """Socket Mode entry point: the envelope is made durable before it is acked.

    r7-A: every events_api envelope lands in the local inbox in ONE sqlite
    transaction — no Slack calls, no admission beyond parsing — and only
    then is acked, so the 3 s Socket Mode budget is met by construction and
    a failed INSERT or a crash before the ack leaves the envelope unacked
    for Slack to redeliver. Admission (subtypes, roles, thread lookups,
    service commands, the queue) runs afterwards in the processor worker.
    A duplicate envelope or a catch-up copy is ignored by the inbox's
    event_key PRIMARY KEY or (channel, ts) unique index and still acked.
    Interactive envelopes (approval clicks) keep the immediate ack: their
    handling is idempotent through its own store claims, and a human can
    always click again.
    """
    from tools.hh.safelog import log_exc

    if envelope.type != "events_api":
        try:
            client.send_socket_mode_response({"envelope_id": envelope.envelope_id})
        except Exception as exc:  # noqa: BLE001
            log_exc(logger, "envelope ack", exc)
            return
        if envelope.type == "interactive":
            try:
                eng.handle_interactive(envelope.envelope_id, envelope.payload)
            except Exception as exc:  # noqa: BLE001
                log_exc(logger, "interactive handling", exc)
        return

    def ack_envelope() -> None:
        # Best effort, never raising: the inbox row is already durable, a
        # failed ack is logged, Slack redelivers, and the redelivery is a
        # deduped no-op that acks again.
        try:
            client.send_socket_mode_response({"envelope_id": envelope.envelope_id})
        except Exception as exc:  # noqa: BLE001
            log_exc(logger, "envelope ack", exc)

    event = envelope.payload.get("event")
    if not event:
        ack_envelope()  # nothing to decide: ack so Slack stops redelivering
        return
    event_key = envelope.payload.get("event_id")
    if not isinstance(event_key, str) or not event_key:
        event_key = envelope.envelope_id  # the payload's event_id is the dedupe key
    try:
        eng.receive(event_key, event)
    except Exception as exc:  # noqa: BLE001
        # No ack: nothing is durable, Slack redelivers (and the catch-up
        # pass covers the channels and the served threads).
        log_exc(logger, "inbox insert", exc)
        return
    ack_envelope()
    eng.wake()


def _watch_router(store, audit_writer, slack, routes, state_dir, bot_user, runner=None, inbox=None):
    """Stage 2 of watch mode (task #66): thread replies from the bot, escalations
    to the coordinator inbox, the approver question in the thread.

    Thread posts go out as the bot (the Slack bot token), never as the owner.
    The only owner DM left is the stage-3 bus question (`[watch.bus]`,
    require_owner_yes untouched); sayd refuses any other kind on the socket.
    """
    from tools.hh import audit, orchestrator, sayd
    from tools.hh import route as route_mod

    cfg = route_mod.settings(routes)
    if not cfg.enabled:
        return None
    recipient = roles.owner_id(routes) or orchestrator.OWNER_USER_ID

    def post(channel, text, thread_ts):
        return slack.post(channel, text, thread_ts=thread_ts)

    def owner_dm(text):
        # Stage-3 bus questions ONLY ([watch.bus], require_owner_yes stays).
        # No other route may DM the owner (owner decision 17.12.2026).
        return sayd.post_owner_question(slack, orchestrator.OWNER_USER_ID, recipient, text, audit=audit_writer)

    def escalate(key, title, body_lines):
        if inbox is None:
            return False
        return bool(inbox.submit(key, title, body_lines))

    now = lambda: audit.msk_now().timestamp()
    sink = None
    from tools.hh import bus as bus_mod

    if bus_mod.settings(routes).enabled:
        # Stage 3: orca-bus issues through the listener's own gh (as hh-ticket);
        # proposed only, the owner's «да» in the DM thread starts them.
        sink = bus_mod.OrcaBusSink(store=store, audit=audit_writer, routes=routes,
                                   issues=bus_mod.GhIssues(sayd.GhRunner()), owner_dm=owner_dm, now=now)
        if not sink.verify_author():
            # Review #72 p.6: orca-bus takes only its owner's issues; the reason is in the log.
            sink = None

    def owner_reply(dm_channel, thread_ts, text):
        return sayd.post_owner_thread_reply(slack, orchestrator.OWNER_USER_ID, recipient, dm_channel,
                                            thread_ts, text, audit=audit_writer)

    def owner_find(marker):
        # Review #68 p.10: after a crash between the DM and its recorded ts, the
        # bot's own recent DM to the owner carrying the item's marker is the question.
        import time as _time

        try:
            channel = slack.open_dm(recipient)
            messages, _cursor = slack.history(channel, oldest=str(_time.time() - 7 * 86400),
                                              latest=str(_time.time() + 60), limit=100)
        except Exception as exc:  # noqa: BLE001 - never the Slack error text
            logger.error("route owner find: %s", type(exc).__name__)
            return None
        for message in messages:
            if bot_user and message.get("user") == bot_user and marker in str(message.get("text") or ""):
                return channel, str(message.get("ts") or "")
        return None

    def local(prompt, item):
        # Review #68 p.4: the local answer is a registered read-only report turn (hh-read on the
        # item's channel, the report model and tools), run in the hh-watch thread, bounded by
        # `[watch] local_timeout_s`; without a turn runner there is no local answer (owner).
        if runner is None:
            return ""
        return runner.local_turn(prompt, channel=item["channel"], thread_ts=item["thread_ts"],
                                 who=str(item.get("who") or ""), timeout=cfg.local_timeout_s)

    return route_mod.Router(
        store=store, audit=audit_writer, routes=routes, post=post, owner_dm=owner_dm, owner_find=owner_find,
        local=local, inbox=escalate,
        bus=sink, now=now, bot_user=bot_user, owner_reply=owner_reply)


def _owner_digest(store, audit_writer, slack, routes, inbox=None):
    """The watch-queue digest (task #65): no model, in-process delivery.

    `[watch.sink]` is re-read from routes.toml on change, so `mode = "none"`
    stops it without a restart. The default mode `coordinator_inbox` sends
    the digest as one coordinator-inbox record (no Slack); the legacy
    `owner_dm_digest` mode keeps the owner DM through sayd (the recipient is
    the configured owner; sayd refuses any other id).
    """
    from tools.hh import audit, orchestrator, sayd
    from tools.hh import digest as digest_mod
    from tools.hh import inbox as inbox_mod

    recipient = roles.owner_id(routes) or orchestrator.OWNER_USER_ID
    reader = digest_mod.RoutesReader(ROUTES_FILE, routes)

    def send(text: str) -> bool:
        if digest_mod.sink_settings(reader()).mode == digest_mod.COORDINATOR_MODE:
            if inbox is None:
                # Без настоящего inbox'а никакой тихой записи в файл, который
                # никто не читает: сбой вслух (журнал + аудит), отправка False —
                # Digest повторит попытку на следующем тике.
                logger.error("owner digest: coordinator_inbox без inbox, сводка не отправлена")
                audit_writer.record("watch-digest-failed", reason="inbox-unwired")
                return False
            return bool(inbox.submit(inbox_mod.content_key("digest", text[:2000]),
                                     "H_H: сводка очереди", [text]))
        return sayd.post_watch_digest(slack, orchestrator.OWNER_USER_ID, recipient, text, audit=audit_writer)

    return digest_mod.Digest(store=store, audit=audit_writer, send=send, routes=reader,
                             now=lambda: audit.msk_now().timestamp())


def _make_lead(*, routes, store, poster, bot_user, gh, audit, now, dispatcher, handoff):
    settings = routing.lead_settings(routes)
    if not settings["enabled"]:
        return None
    from tools.hh import lead, site_client, site_review, site_shots

    site = reviewer = shots = None
    config = settings.get("site")
    if (isinstance(config, dict) and {"host", "key"} <= config.keys() <= {"host", "key", "shots_host"}
            and all(isinstance(config[key], str) and config[key] for key in ("host", "key"))):
        try:
            site = site_client.SiteClient(config["host"], config["key"], cancel=dispatcher._stop)
        except ValueError:
            logger.warning("Некорректная настройка [lead.site]; установка выключена")
        else:
            reviewer = site_review.Reviewer(cancel=dispatcher._stop)
            if config.get("shots_host"):
                name = lead.SITE_ORIGIN.partition("://")[2]  # The tunnel ends behind the server's TLS.
                shots = lambda urls: site_shots.capture(  # noqa: E731 - one bound call
                    f"http://{name}", urls, host_map=(name, config["shots_host"]))
    return lead.Lead(store=store, routes=routes, poster=poster, bot_user=bot_user, gh=gh, audit=audit,
                     now=now, model=lead.IsolatedModel(dispatcher, handoff), site=site.copy if site else None,
                     hands=site, reviewer=reviewer, cancel=dispatcher._stop, shots=shots)


def main() -> int:
    """Real entry point: tokens from env, one lock, one Socket Mode connection."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from tools.hh import audit, config, lock
    from tools.hh import store as store_mod
    from tools.hh.slack_ops import Slack

    state_dir = Path.home() / ".local" / "state" / "hh"
    try:
        config.protect_listener()
        bot, app = config.consume_tokens()
    except (config.SecretError, OSError) as exc:
        logger.error("startup failed: %s", type(exc).__name__)
        return 2
    try:
        lock_fd = lock.acquire(state_dir / "listener.pid")
    except lock.LockBusy:
        logger.error("startup failed: LockBusy")
        return 3
    eng = None
    sayd_thread = None
    dispatcher = None
    try:
        store = store_mod.Store(state_dir / "state.db")
        audit_writer = audit.Audit(state_dir)
        from slack_sdk import WebClient  # import only after secrets are validated
        from slack_sdk.socket_mode import SocketModeClient

        try:
            # A lost post ACK must return to the listener, not trigger an SDK resend.
            web = WebClient(token=bot, retry_handlers=[])
            bot_user = web.auth_test()["user_id"]
            slack = Slack(web, audit=audit_writer, bot_user=bot_user)
        except Exception as exc:  # noqa: BLE001
            log_startup_failure(exc)
            return 4

        from tools.hh import approvals, opsrun, orchestrator, routing, sayd, turns

        try:
            routes = routing.with_local_lead(load_routes(ROUTES_FILE), LEAD_FILE)
            routing.validate_work_layout(routes, Path.home())
        except ValueError as exc:
            # PR-1a: e.g. a nonempty [relay].apps — connector posts are always
            # ignored, so the config must not promise otherwise. Fail closed
            # with the clear message instead of starting half-configured.
            logger.error("routes.toml: %s", exc)
            return 2
        # Two ops clients of two route classes (PR-2): normal hh-ops gets
        # ONLY the read client (the core server dispatcher, [hosts.read]);
        # the approvals gate gets the money-only client (the adjust host,
        # [hosts.money] or the legacy flat fields). Each class guard makes
        # the other route's lines impossible even by misuse.
        ops = opsrun.Runner()
        money_ops = opsrun.Runner(cls=opsrun.CLS_MONEY)
        gh = sayd.GhRunner()
        # The coordinator inbox (owner decision 17.12.2026): one sink for every
        # escalation that must not reach the owner. Same gh runner, same repo
        # family as hh-ticket; gh failure keeps the record in the fallback file.
        from tools.hh import inbox as inbox_mod
        from tools.hh.safelog import log_exc

        inbox = inbox_mod.Inbox(state_dir=state_dir, gh=gh, audit=audit_writer)
        # Resolve unfinished tickets before the socket starts serving.
        sayd.reconcile_tickets(store, gh, routes, audit=audit_writer, poster=slack)
        # One hh-say endpoint for the whole process; children (claude, hh-say)
        # talk to it over the local socket and never see a token. Refusals are
        # audited with a reason code (e.g. owner-dm outside the wrap-up).
        socket_path = state_dir / "runtime" / "hh-say.sock"
        sayd_thread = sayd.start(
            socket_path, store, slack, orchestrator.OWNER_USER_ID,
            lambda profile: routing.profile_style(routes, profile),
            audit=audit_writer,
            bot_user=bot_user,
            ops=ops,
            gh=gh,
            routes=routes,
            inbox=inbox,
        )
        store.close_all_open_turns(now=audit.msk_now().isoformat(timespec="seconds"))
        store.sweep_closed_turn_say_fields()
        runner = turns.TurnRunner(
            store=store,
            audit=audit_writer,
            poster=slack,
            state_dir=state_dir,
            claude=orchestrator.ClaudeCli(),
            replies=slack.replies,
            now=lambda: audit.msk_now().timestamp(),
            day=lambda: audit.msk_now().date().isoformat(),
            bot_user=bot_user,
            socket_path=str(socket_path),
            profile_style=lambda profile: routing.profile_style(routes, profile),
            batch_window_s=prefilter.batch_settings(routes)[0],
            batch_max_wait_s=prefilter.batch_settings(routes)[1],
            routes=routes,
            inbox=inbox,
        )
        from tools.hh import watch as watch_mod

        watch_cfg = watch_mod.settings(routes)
        watcher = None
        if watch_cfg.enabled:
            # The enabled-at mark bounds the catch-up: no history older than it.
            store.watch_enabled_at(now=audit.msk_now().timestamp())
            watcher = watch_mod.Watcher(
                store=store, audit=audit_writer, routes=routes,
                triage=watch_mod.ClaudeTriage(cwd=state_dir / "watch-triage"),
                now=lambda: audit.msk_now().timestamp(),
                day=lambda: audit.msk_now().date().isoformat(),
                bot_user=bot_user,
                digest=_owner_digest(store, audit_writer, slack, routes, inbox),
                router=_watch_router(store, audit_writer, slack, routes, state_dir, bot_user, runner, inbox),
            )
        gate = approvals.Approvals(store=store, poster=slack, audit=audit_writer, routes=routes, bot_user=bot_user, ops=money_ops)
        eng = Listener(
            routes=routes,
            bot_user=bot_user,
            owner_id=orchestrator.OWNER_USER_ID,
            store=store,
            audit=audit_writer,
            poster=slack,
            turn_runner=runner.run_pending,
            day=lambda: audit.msk_now().date().isoformat(),
            approvals=gate,
            now=lambda: audit.msk_now().timestamp(),
            sayd_dead=sayd_thread.is_dead,  # type: ignore[attr-defined]
            watcher=watcher,
            gh=gh,
        )

        # Finding A4: the app token rides in the Socket Mode client; its creation
        # and connect run inside the guarded handler so no exception text (which
        # once carried a token header) can reach a log or a traceback.
        try:
            client = SocketModeClient(app_token=app, web_client=web)

            client.socket_mode_request_listeners.append(lambda client_, envelope: on_envelope(eng, client_, envelope))
            client.connect()
        except Exception as exc:  # noqa: BLE001 - the app token may appear in the exception text
            log_startup_failure(exc)
            return 5
        # The inbox worker (r7-A): one loop for every admitted message,
        # started only after the socket is up (round 3 D) — every
        # early-return path then leaves no hh-inbox thread behind, and a
        # failed startup never strands a worker inside a 900 s turn. It
        # still drains leftovers at startup: the inbox is durable and the
        # loop's first pass empties it; the envelopes they came in on are
        # long acked, the rows themselves are the durable request. Stopped
        # by the finally below and by atexit before the catch-up timer.
        eng.start_processor()
        # Catch-up (20.11.2026): Socket Mode drops events while disconnected.
        # One pass right after the connect, then every 10 minutes, feeding what
        # was missed through the same admission path; see tools/hh/catchup.py.
        from tools.hh import catchup as catchup_mod

        catch = catchup_mod.CatchUp(
            store=store, audit=audit_writer, poster=slack, routes=routes,
            handle=eng.receive, bot_user=bot_user,
            now=lambda: audit.msk_now().timestamp(),
        )
        catch.start()
        # PR-1b slice 1: the work-item dispatcher (lands DARK — an empty
        # [work].worker_user makes its isolation preflight refuse every
        # launch). Its own thread, started/stopped like the others; the
        # restart reconcile of crash-left `working` rows runs first inside
        # the thread, before any claim. Round 3: the git side is a BUNDLE
        # HAND-OFF — a listener-only private clone per repo plus per-item
        # in/ + out/ dirs under a task-owned root OUTSIDE the protected
        # paths; the worker never gets GitHub credentials, the listener
        # never runs git in anything the worker can write; the preflight
        # guards the ONE protected list with positive-marker probes.
        from tools.hh import work_runtime, workrun
        from tools.hh.routing import (
            work_claude_bin,
            work_handoff_root,
            work_runtime_root,
        )

        runtime_expectations = None
        runtime_cfg = work_runtime_root(routes)
        if runtime_cfg is not None:
            source_root = Path(__file__).resolve().parents[2]
            try:
                work_runtime.publish(runtime_cfg, source_root)
            except OSError as exc:
                logger.error("work runtime: %s", exc)
                return 2
            current = work_runtime.resolve_current(runtime_cfg)
            runtime_expectations = workrun.RuntimeExpectations(
                hook_path=current / "tools" / "hh" / "deny_hook.py",
                claude_bin=work_claude_bin(routes),
                runtime_root=runtime_cfg,
                source_root=source_root,
            )
        handoff_root = work_handoff_root(routes, Path.home())
        work_runner = workrun.CommandRunner()
        git_side = workrun.BundleGitSide(runner=work_runner, root=handoff_root)
        hook_probe_root = handoff_root / ".probe"
        try:
            handoff_root.mkdir(parents=True, exist_ok=True)
            hook_probe_root.mkdir(parents=True, exist_ok=True)
            hook_probe_root.chmod(0o700)
        except OSError as exc:
            logger.error("work handoff layout: %s", exc)
            return 2
        if runtime_expectations is not None:
            runtime_expectations.handoff_root = handoff_root
        dispatcher = workrun.WorkDispatcher(
            store=store,
            audit=audit_writer,
            poster=slack,
            routes=routes,
            launcher=workrun.SudoWorkerLauncher(runner=work_runner),
            gh=gh,
            git=git_side,
            replies=slack.replies,
            bot_user=bot_user,
            preflight=workrun.Preflight(runner=work_runner,
                                        protected=workrun.protected_paths(
                                            state_db=state_dir / "state.db",
                                            socket_dir=state_dir / "runtime"),
                                        runtime=runtime_expectations,
                                        git=git_side,
                                        handoff_probe=hook_probe_root),
            now=lambda: audit.msk_now().timestamp(),
            inbox=inbox,
            listener_home=Path.home(),
        )
        dispatcher.lead = _make_lead(
            store=store, routes=routes, poster=slack, bot_user=bot_user, gh=gh, audit=audit_writer,
            now=lambda: audit.msk_now().timestamp(), dispatcher=dispatcher,
            handoff=workrun.BundleGitSide(runner=work_runner, root=handoff_root / "lead"),
        )
        if dispatcher.lead is not None:
            dispatcher.lead.adopt_tickets()
        dispatcher.start()
        import atexit

        atexit.register(eng.stop_processor)  # LIFO: stops after the catch-up below
        atexit.register(catch.stop)
        atexit.register(dispatcher.stop)
        logger.info("H_H listener started")
        import signal

        def stop_on_sigterm(_signum, _frame):
            raise SystemExit(0)  # run atexit cleanup, including the hh-say socket

        signal.signal(signal.SIGTERM, stop_on_sigterm)
        idle = threading.Event()
        case_loop = None
        if sayd.case_settings(routes)["enabled"]:
            from tools.hh import cases

            case_loop = cases.CaseLoop(store=store, gh=gh, routes=routes, poster=slack, audit=audit_writer,
                                       inbox=inbox)
        while not idle.wait(TICKET_RETRY_S):  # run until the unit stops us
            # Round 9, review finding 1: a dead hh-say accept thread must end
            # the process non-zero - Restart=always / OnFailure and the
            # watchdog all see it; codes 2-5 are taken by startup failures.
            if sayd_thread.is_dead():  # type: ignore[attr-defined]
                logger.error("hh-say accept thread died: exiting non-zero so the unit restarts us")
                return 6
            sayd.reconcile_tickets(store, gh, routes, audit=audit_writer, poster=slack)
            sayd.retry_ops_owner_alerts(store, slack, audit=audit_writer, inbox=inbox)
            try:
                if case_loop is not None:
                    case_loop.tick()
            except Exception as exc:  # noqa: BLE001 - the next pass retries
                log_exc(logger, "case loop", exc)
            inbox.drain()  # fallback-file records: standalone units' notices too
        return 0
    finally:
        # Round 3 D (clean exit): every exit path — early return or the end
        # of the idle loop — stops and joins the inbox worker (bounded
        # join inside stop_processor, logged when it is not enough) and
        # releases the listener lock, so nothing outlives main() in-process
        # and consecutive runs start clean.
        if eng is not None:
            eng.stop_processor()
        if dispatcher is not None:
            # PR-1b R2 fix 4: stop keeps the thread ref, cancels a running
            # turn's process group and joins bounded.
            dispatcher.stop()
        if sayd_thread is not None:
            # Round 4, review finding 3: stop AND bounded-join every started
            # thread (hh-say included); the stop shuts the listening socket
            # down, so accept() returns and the join is prompt.
            sayd_thread.stop()  # type: ignore[attr-defined]
            sayd_thread.join(timeout=SAYD_JOIN_S)
            if sayd_thread.is_alive():
                logger.warning("hh-say thread still alive after a %.0fs join", SAYD_JOIN_S)
        if dispatcher is not None and dispatcher.thread_alive():
            # R2 fix 4: main must never return (or release the listener lock)
            # while the dispatcher thread is alive — exit non-zero and let
            # process exit release the lock; the crash-left `working` row is
            # settled by the next start's reconcile, never a second run.
            logger.critical("hh-work dispatcher still alive at exit: "
                           "leaving the lock to process exit")
            raise SystemExit(7)
        lock.release(lock_fd)


def log_startup_failure(exc: BaseException) -> None:
    from tools.hh.safelog import log_exc

    log_exc(logging.getLogger("hh"), "startup", exc)


if __name__ == "__main__":
    raise SystemExit(main())
