"""Code-bound approval of a proposed points adjustment (listener side).

The model only proposes (sayd posts the proposal with two buttons and
stores a pending row). Approval is a click on one of those buttons, decided
HERE from the interactive payload Slack sends, never by a model turn; thread
text and reactions never approve anything. A click counts only when:

- the clicker is a human approver from `[roles] extended`, not the bot;
- its channel and message ts are the stored proposal's, and the button
  value is that proposal's op_id;
- the row is pending (activated, not void, not expired) and its stored
  payload still matches the fingerprint — checked inside the claim, an
  atomic compare-and-set, so a redelivered or double click never passes twice.

«Отменить» from an approver voids the proposal. After the claim the listener
re-checks the fingerprint, runs the dispatcher `adjust` with the SAME op_id
and the approving user, and records the outcome. An unclear outcome is
retried once with the same op_id (prod idempotency); a conflict or an error
ends in state failed and is never re-run with a new op_id. Every outcome
replaces the proposal message with a fixed result text without buttons;
that update is best-effort, the store holds the truth.
"""
from __future__ import annotations

import logging
import time

from tools.hh import adjust, ops_registry, roles
from tools.hh.safelog import log_exc
from tools.hh.slack_ops import SlackError

logger = logging.getLogger("hh")

EXECUTE_ATTEMPTS = 2


class Approvals:
    def __init__(self, *, store, poster, audit, routes, bot_user: str, ops=None, clock=time.time) -> None:
        self.store = store
        self.poster = poster
        self.audit = audit
        self.routes = routes
        self.bot_user = bot_user
        self.ops = ops
        self._clock = clock

    def handle_action(self, payload: object, envelope_id: str) -> str:
        """One interactive payload: a click on a proposal button, or ignored."""
        click = adjust.click(payload)
        if click is None:
            self.audit.record("ignored", event_id=envelope_id, source="interactive")
            return "ignored"
        ids = {"event_id": envelope_id, "op_id": click.op_id, "user": click.user}
        if click.user == self.bot_user or roles.role_of({"user": click.user}, self.routes) != roles.Role.EXTENDED:
            return self._refuse(ids, "not-approver")
        row = self.store.adjust_proposal(click.op_id)
        if row is None or (row["channel"], row["proposal_ts"]) != (click.channel, click.message_ts):
            return self._refuse(ids, "binding")
        if click.action == adjust.CANCEL_ACTION:
            return self._cancel(row, ids)
        return self._approve(row, ids)

    def _refuse(self, ids: dict, reason: str) -> str:
        self.audit.record("adjust-refused", reason=reason, **ids)
        return "adjust-refused"

    def _cancel(self, row: dict, ids: dict) -> str:
        if not self.store.void_adjust_proposal(row["op_id"]):
            return self._refuse(ids, "not-pending")
        self.audit.record("adjust-void", fp=row["fingerprint"][:12], reason="cancel", **ids)
        self._show(row, "cancelled")
        return "adjust-void"

    def _approve(self, row: dict, ids: dict) -> str:
        approver = ids["user"]
        if not self.store.claim_adjust_execution(row["op_id"], approver, channel=row["channel"],
                                                 proposal_ts=row["proposal_ts"], now=self._clock()):
            if row["state"] == "pending" and self.store.adjust_proposal(row["op_id"])["state"] == "expired":
                self.audit.record("adjust-expire", fp=row["fingerprint"][:12], **ids)
                self._show(row, "expired")
                return "adjust-expired"
            return self._refuse(ids, "claim")
        self.audit.record("adjust-approve", event_id=ids["event_id"], op_id=row["op_id"], fp=row["fingerprint"][:12],
                          approver=approver, via="button")
        return self._execute(row["op_id"], approver, ids["event_id"])

    # --- execution (after the claim only) ---------------------------------------
    def _execute(self, op_id: str, approver: str, event_key: str) -> str:
        row = self.store.adjust_proposal(op_id)
        if row is None:
            self.audit.record("adjust-execute", event_id=event_key, op_id=op_id, outcome="missing", attempts=0)
            return "adjust-failed"
        line = self._bound_line(row, approver)
        if line is None:
            return self._finish(row, "tampered", event_key, attempts=0)
        if self.ops is None or not self.ops.configured():
            return self._finish(row, "not-configured", event_key, attempts=0)
        kind, attempts = "unknown", 0
        while kind == "unknown" and attempts < EXECUTE_ATTEMPTS:
            attempts += 1
            try:
                result = self.ops.ssh(line)
            except Exception as exc:  # noqa: BLE001 - the outcome is unknown, never a crash mid-claim
                log_exc(logger, "adjust execute", exc)
                result = {"exit": None, "timeout": False}
            kind = adjust.outcome(result)
        return self._finish(row, kind, event_key, attempts)

    def _bound_line(self, row: dict, approver: str) -> str | None:
        """The dispatcher line for the claimed row, only if it still matches its fingerprint."""
        if row["state"] != "executing" or row["approver"] != approver or not isinstance(row["payload"], dict):
            return None
        try:
            expected = adjust.fingerprint(op_id=row["op_id"], channel=row["channel"],
                                          thread_ts=row["thread_ts"], **row["payload"])
        except TypeError:
            return None
        if expected != row["fingerprint"]:
            return None
        return adjust.dispatch_line(row["payload"], op_id=row["op_id"], approver=approver,
                                    cap=ops_registry.ADJUST_CAP)

    def _finish(self, row: dict, kind: str, event_key: str, attempts: int) -> str:
        state = "succeeded" if kind in ("ok", "replayed") else "failed"
        self.store.finish_adjust(row["op_id"], state, kind)
        self.audit.record("adjust-execute", event_id=event_key, op_id=row["op_id"], fp=row["fingerprint"][:12],
                          approver=row["approver"], outcome=kind, attempts=attempts)
        self._show(row, kind)
        return "adjust-executed" if state == "succeeded" else "adjust-failed"

    def _show(self, row: dict, kind: str) -> None:
        """Best-effort: the proposal message becomes its fixed result, without buttons."""
        try:
            self.poster.update_proposal(row["channel"], row["proposal_ts"],
                                        adjust.result_text(kind, row["payload"], row["op_id"]))
        except (KeyError, TypeError, SlackError):
            self.audit.record("adjust-post-failed", op_id=row["op_id"])
