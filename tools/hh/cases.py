"""One complaint = one GitHub issue, followed until staff got the answer.

A ticket (hh-ticket or a site handoff) starts a case; this module is the way
back. Every POLL_S the listener's idle loop reads each open case:

- the issue is closed and has an `hh-reply:` comment of a trusted login ->
  that text goes to the complaint thread, then the case and its watch_queue
  rows are closed. `hh-reply: -` closes without a post (already answered);
- closed without `hh-reply:` -> nothing is posted: "fixed" is never invented;
- nobody holds the case (no worker, no assignee), or it is stuck -> one
  coordinator issue per project lists it, again every RAISE_EVERY_S.

An assignee means "a person has it": the case is quiet for TAKEN_S after the
issue's last change, and the isolated worker does not start on it. No model
is called here, and no complaint text leaves the listener.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone

from tools.hh import inbox as inbox_mod
from tools.hh import roles, sayd
from tools.hh.routing import lead_owns
from tools.hh.safelog import log_exc
from tools.hh.slack_ops import ACK_REACTION, SlackError, SlackPostRejected

logger = logging.getLogger("hh")

POLL_S = 300.0
RAISE_EVERY_S = 3 * 86400.0
WORKER_GRACE_S = 2 * 3600.0
TAKEN_S = 48 * 3600.0
NO_ISSUE_GRACE_S = 3600.0
# Each part of a pass stops here (a hanging GitHub must not hold the listener's idle
# loop); the next pass starts with the cases tried longest ago.
ADOPT_BUDGET_S = 20.0
PASS_BUDGET_S = 60.0
ANSWERED_BUDGET_S = 20.0
RAISE_LINES = 40  # the coordinator inbox cuts a record at 60 lines
# A row younger than this may still be inside the hh-say request that wrote it.
IN_FLIGHT_S = 180.0
ACK_LATE_TEXT = sayd.SITE_DIGEST_ACK
LATER_TEXT = "Это ответ на одну жалобу из этого треда, не на остальные сообщения."
SEND_WHY = "ответ не уходит в Slack"
UNREAD_WHY = "GitHub не отвечает"
CHANGING_WHY = "задача меняется при каждой проверке, ответ не отправлен"
CLOSED_WHY = f"закрыта без «{sayd.REPLY_PREFIX}»"
SHARED_WHY = "одна задача на два обращения, ответ не отправлен"
EDITED_WHY = f"комментарий «{sayd.REPLY_PREFIX}» исправляли или скрыли, бот такой не отправляет: нужен новый"
TAKEN_BACK_WHY = f"новый ответ не дошёл и отозван, в треде прежний: нужен «{sayd.REPLY_PREFIX}» или «{sayd.REPLY_PREFIX} -»"
# An answered issue is looked at once an hour for two weeks: the fix may not have helped.
AFTER_ANSWER_S = 14 * 86400.0
AFTER_ANSWER_EVERY_S = 3600.0
_POLL_MARK = "cases:last-poll"
# #1248: the one line a staff word gets while its case is open — no question, no read-only
# excuse, just that it reached the request. 👀 comes first; this is for when Slack refuses it.
CASE_WORD_ACK = "Добавил к вашей просьбе."
WORD_ACK_IN_FLIGHT_S = 60.0  # younger than this the listener may still be posting it
WORD_ACK_GIVE_UP_S = 86400.0
ACK_BUDGET_S = 20.0
WORD_LINKS = 10


def _epoch(value: object) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def newest_reply(comments: object, authors: frozenset[str]) -> dict | None:
    """The last `hh-reply:` comment of a trusted login: its GitHub id, time and text, and the ids of
    every comment up to it. An older comment edited into an answer later is not a newer one.
    edited: GitHub names the author, not who changed the text, so an edited one is never sent.
    A hidden one was taken back: it counts as edited."""
    newest, seen = None, []
    for comment in comments if isinstance(comments, list) else []:
        if not isinstance(comment, Mapping):
            continue
        name = str(comment.get("id") or comment.get("createdAt"))
        seen.append(name)
        author, body = comment.get("author"), comment.get("body")
        if (isinstance(author, Mapping) and author.get("login") in authors and isinstance(body, str)
                and body.lstrip().startswith(sayd.REPLY_PREFIX)):
            newest = {"id": name, "at": _epoch(comment.get("createdAt")), "seen": list(seen),
                      "edited": comment.get("includesCreatedEdit") is not False or bool(comment.get("isMinimized")),
                      "text": body.lstrip()[len(sayd.REPLY_PREFIX):].strip()}
    return newest


def _in_doubt(case: dict) -> bool:
    """sending holds the owed answer from its first sight until one arrives. lost: no post of it is under
    way. Without lost a post was started and the thread has not told yet whether it arrived."""
    return bool(case["sending"]) and not json.loads(case["sending"]).get("lost")


def acknowledge_word(store, poster, channel: str, thread_ts: str, ts: str, *, now: float) -> bool:
    """👀 on the word, or the line in its thread. False: Slack took neither, the ack stays owed."""
    done = True
    try:
        poster.add_reaction(channel, ts, ACK_REACTION)
    except SlackError:
        try:
            poster.post_thread(channel, thread_ts, CASE_WORD_ACK)
        except SlackError:
            done = False
    store.case_word_ack(channel, ts, done=done, now=now)
    return done


def _is_owed(reply: dict | None, case: dict) -> bool:
    return reply is not None and reply["id"] not in json.loads(case["spent"])


class CaseLoop:
    def __init__(self, *, store, gh, routes: dict, poster, audit, inbox,
                 now: Callable[[], float] = time.time) -> None:
        self._store = store
        self._gh = gh
        self._routes = routes
        self._authors = sayd.case_settings(routes)["authors"]
        self._poster = poster
        self._audit = audit
        self._inbox = inbox
        self._now = now

    def tick(self) -> None:
        now = self._now()
        last = self._store.watch_meta_value(_POLL_MARK)
        if last is not None and 0 <= now - last < POLL_S:
            return
        self._store.set_watch_meta(_POLL_MARK, now)
        self._deadline = time.monotonic() + ADOPT_BUDGET_S
        try:
            self._adopt_site_rows(now)
        except Exception as exc:  # noqa: BLE001 - known cases still move
            log_exc(logger, "case adoption", exc)
        self._store.sync_cases(now=now)
        waiting: dict[str, list[tuple[dict, str]]] = {}
        self._pass(self._store.open_case_keys(), PASS_BUDGET_S, waiting, now)
        # Their own budget: slow open cases must not keep an answered one from its second answer.
        self._pass(self._store.answered_case_keys(watch_s=AFTER_ANSWER_S, tried_before=now - AFTER_ANSWER_EVERY_S),
                   ANSWERED_BUDGET_S, waiting, now)
        self._store.close_settled_watch_rows()
        self._repeat_word_acks(now)
        for case, words in self._store.open_case_words():
            # #1248: what staff wrote in a handed-off thread while its case was open. A case closed
            # before the signal still owes it: nobody else was told.
            # The links, never the text: the coordinator reads the messages in Slack.
            words = words[:WORD_LINKS]  # the rest waits for the next pass
            links = [sayd.message_link(case["channel"], ts) or f"{case['channel']}/{ts}" for ts in words]
            reason = "новое сообщение сотрудника " + " ".join(links)
            entries = waiting.setdefault(case["repo"], [])
            for index, (other, why) in enumerate(entries):
                if (other["channel"], other["thread_ts"]) == (case["channel"], case["thread_ts"]):
                    entries[index] = ({**other, "words": words}, f"{why}; {reason}")  # one record, both facts
                    break
            else:
                entries.append(({**case, "words": words}, reason))
        for channel, thread, trigger in self._store.stale_site_followups(before=now - TAKEN_S):
            case = self._store.case(channel, thread)
            link = sayd.message_link(channel, trigger)
            if case and case["state"] == "closed" and link:
                waiting.setdefault(case["repo"], []).append(
                    (case, f"после ответа осталось уточнение без отметки о результате {link}"))
        for repo, rows in waiting.items():
            self._raise(repo, rows, now)

    def _pass(self, keys: list[tuple[str, str]], budget: float, waiting: dict, now: float) -> None:
        self._deadline = time.monotonic() + budget
        for key in keys:
            if self._late():
                break
            try:
                with sayd.ticket_thread_lock(*key):
                    case = self._store.case(*key)
                    if lead_owns(self._store, self._routes, *key):
                        # A newer lead turn owns all posts. Only settle older explicit receipts.
                        if (case and case["state"] == "closed" and case["issue"]
                                and self._store.has_site_followup(*key)):
                            self._set(case, tried_at=now)
                            info = self._read_issue(case)
                            if info and info["state"] == "CLOSED":
                                reopened = self._last_reopening(case)
                                if reopened is not None and reopened < case["answered_at"]:
                                    self._cover_followups(case, info.get("comments"))
                        continue
                    if case and case["state"] == "closed":
                        self._look_again(case, now)
                    reason = self._advance(case, now) if case and case["state"] == "open" else None
            except Exception as exc:  # noqa: BLE001 - one case must not stop the others
                log_exc(logger, "case", exc)
                continue
            if reason:
                waiting.setdefault(case["repo"], []).append((case, reason))

    def _late(self) -> bool:
        return time.monotonic() > self._deadline

    # -- adoption -------------------------------------------------------------
    def _adopt_site_rows(self, now: float) -> None:
        """Site handoffs without a ticket: a crash in between, or older than this module."""
        self._store.release_carried_rows(untaken_before=now - WORKER_GRACE_S)  # said by the digest, taken when it can be
        enabled_at = self._store.watch_meta_value(sayd.CASES_ENABLED_MARK) or now
        for row in self._store.site_rows_without_ticket(sayd.SITE_INTAKE_CHANNEL, before=now - IN_FLIGHT_S):
            if self._late():
                break
            try:
                sayd.open_site_case(self._store, self._gh, self._routes, self._audit, self._poster,
                                    row["channel"], row["thread_ts"], row["ts"],
                                    worker=row["created_at"] >= enabled_at)
            except Exception as exc:  # noqa: BLE001 - one row must not stop the others
                log_exc(logger, "case site row", exc)

    # -- one case -------------------------------------------------------------
    def _read_issue(self, case: dict) -> dict | None:
        result = self._gh.run(["issue", "view", str(case["issue"]), "-R", case["repo"], "--json",
                               "state,assignees,updatedAt,comments"])
        try:
            data = json.loads(result.get("stdout") or b"") if sayd._gh_ok(result) else None
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("state") not in ("OPEN", "CLOSED"):
            return None
        return data

    def _view(self, case: dict) -> dict | None:
        data = self._read_issue(case)
        if data is None:
            return None
        reply = newest_reply(data.get("comments"), self._authors)
        if _is_owed(reply, case):  # from the first sight: whatever fails next, taking it back does not hide it
            self._set(case, sending=json.dumps({**{name: reply[name] for name in ("id", "at", "seen")}, "lost": True}))
        return data

    def _unread(self, case: dict, now: float) -> str | None:
        self._record("case-view-failed", case)
        return self._lasting(case, UNREAD_WHY, now)

    @staticmethod
    def _lasting(case: dict, why: str, now: float) -> str | None:
        """A passing failure is raised once no pass came to an end for WORKER_GRACE_S. When Slack and
        GitHub fail by turns, that is one trouble under its first name, not a new record each time."""
        if now - (case["seen_at"] or case["created_at"]) <= WORKER_GRACE_S:
            return None
        return case["raised_why"] if case["raised_why"] in (SEND_WHY, UNREAD_WHY, CHANGING_WHY) else why

    def _last_reopening(self, case: dict) -> float | None:
        """GitHub's own record: an answer older than the last reopening is spent, and so is one
        of the same second: GitHub tells no order there. None: not read."""
        result = self._gh.run(["api", f"repos/{case['repo']}/issues/{case['issue']}/events?per_page=100", "--paginate",
                               "--jq", '.[] | select(.event == "reopened") | .created_at'])
        if not sayd._gh_ok(result):
            return None
        return max((_epoch(line) for line in (result.get("stdout") or b"").decode().split()), default=0.0)

    def _look_again(self, case: dict, now: float) -> None:
        """An answered case goes on when a person reopened the issue or wrote one more answer."""
        self._set(case, tried_at=now)
        info = self._view(case)
        if info is None:
            return
        more = bool(case["sending"])  # an owed answer was seen, now or right before a stop
        # GitHub's times against GitHub's time of the delivered comment: no other clock is asked.
        if not more and info["state"] == "CLOSED" and _epoch(info.get("updatedAt")) >= case["answered_at"]:
            reopened = self._last_reopening(case)  # opened and closed between two looks
            more = reopened is None or reopened >= case["answered_at"]  # not read: an open case is raised when it lasts
        if info["state"] == "OPEN" or more:
            # raised_at stays: it tells the next record to the coordinator from an earlier equal one.
            self._set(case, state="open", closed_at=None, raised_why=None, seen_at=now)
            self._record("case-reopened", case)
        else:  # only now: past the watched time this ends the watch
            self._set(case, seen_at=now)

            self._cover_followups(case, info.get("comments"))

    def _cover_followups(self, case: dict, comments: object) -> None:
        """A coordinator can acknowledge one already answered clarification without posting again."""
        if not isinstance(comments, list):
            return
        for comment in comments:
            if not isinstance(comment, Mapping) or not isinstance(comment.get("author"), Mapping):
                continue
            match = re.fullmatch(r"hh-covered: ([0-9]{10}\.[0-9]{6})", str(comment.get("body")).strip())
            if (not match or comment["author"].get("login") not in self._authors
                    or comment.get("includesCreatedEdit") is not False or comment.get("isMinimized") is not False):
                continue
            if self._store.issue_of_another_thread(case["repo"], case["issue"], case["channel"], case["thread_ts"]):
                return
            if self._store.cover_site_followup(case["channel"], case["thread_ts"], match[1],
                                               at=_epoch(comment.get("createdAt"))):
                self._record("case-followup-covered", case, trigger_ts=match[1], comment=comment.get("id"))

    def _advance(self, case: dict, now: float) -> str | None:
        """Move one case; returns the reason when a person has to take it."""
        reason, read = self._move(case, now)
        # An owed ack is said only in a pass that read the issue: a temporary GitHub failure does
        # not cancel it, the first pass that reads sends it. A younger one is being said by its own request.
        if (read and not _in_doubt(case) and case["ack_due"] and case["issue"] is not None
                and now - case["created_at"] > IN_FLIGHT_S):
            self._late_ack(case)
        return reason

    def _move(self, case: dict, now: float) -> tuple[str | None, bool]:
        """Move one case; (the reason when a person has to take it, whether the issue was read)."""
        self._set(case, tried_at=now)
        if case["issue"] is None:
            return ("задача не создана" if now - case["created_at"] > NO_ISSUE_GRACE_S else None), False
        if _in_doubt(case):  # a post was started: only the thread knows how it ended
            try:
                self._settle(case)
            except Exception as exc:  # noqa: BLE001 - nothing is known yet, nothing is changed
                log_exc(logger, "case thread", exc)
                self._record("case-thread-failed", case)
                return self._lasting(case, SEND_WHY, now), False
        if self._store.issue_of_another_thread(case["repo"], case["issue"], case["channel"], case["thread_ts"]):
            self._set(case, seen_at=now)  # tied so before this module: whose answer it holds, only a person knows
            return SHARED_WHY, False
        info = self._view(case)
        if info is None:
            return self._unread(case, now), False
        return self._read_case(case, info, now), True

    def _read_case(self, case: dict, info: dict, now: float) -> str | None:
        """The pass goes on with an issue it has read."""
        # seen_at: the last pass that came to an end. One that could not read, or does not know
        # whether its answer arrived, did not.
        if info["state"] == "CLOSED":
            reply, reopened = newest_reply(info.get("comments"), self._authors), 0.0
            fresh = _is_owed(reply, case)
            if fresh and (reply["edited"] or not reply["text"]):
                self._set(case, seen_at=now)
                return EDITED_WHY if reply["edited"] else CLOSED_WHY
            if fresh or case["answered_at"] is not None:
                reopened = self._last_reopening(case)
                if reopened is None:
                    return self._unread(case, now)
            if fresh and reply["at"] > reopened:
                # Read both once more right before the send: any change meanwhile is a new story.
                # The reopenings too: updatedAt does not show one within the same second.
                again = self._view(case)
                since = self._last_reopening(case)
                if again is None or since is None:
                    return self._unread(case, now)
                if again != info or since != reopened:
                    return self._lasting(case, CHANGING_WHY, now)  # the next pass starts from what stands now
                return self._answer(case, reply, now)
            self._set(case, seen_at=now)
            if case["answered_at"] is not None and reopened < case["answered_at"]:
                if case["sending"]:  # a newer answer was seen, did not arrive and stands no more: the thread may tell a wrong story
                    return TAKEN_BACK_WHY
                # The thread has the answer, and nothing newer stands.
                self._set(case, state="closed", closed_at=now)
                self._record("case-closed", case, posted=True)
                return None
            return CLOSED_WHY
        self._set(case, seen_at=now)
        if info.get("assignees"):
            quiet = now - _epoch(info.get("updatedAt"))
            return None if quiet < TAKEN_S else "исполнитель молчит больше двух суток"
        item = self._store.work_item(case["channel"], case["thread_ts"])
        if item is None:
            return "без исполнителя"
        if item["state"] == "working":
            return None
        if item["state"] == "queued":
            waited = now - item["created_at"] > WORKER_GRACE_S
            return f"автоход ждёт: {item['reason'] or 'очередь'}" if waited else None
        if item["state"] == "proposed":
            return f"готов PR {item['pr']}, нужна проверка"
        return f"автоход без правки: {item['reason'] or item['state']}"

    def _settle(self, case: dict) -> None:
        """Did the started post arrive? The message carries the id of its GitHub comment (block_id)."""
        sent = json.loads(case["sending"])
        if self._poster.has_block(case["channel"], case["thread_ts"], f"hh-case-{sent['id']}"):
            self._delivered(case, sent)
        else:
            self._set(case, sending=json.dumps({**sent, "lost": True}))

    def _delivered(self, case: dict, sent: dict, **values) -> None:
        """Every comment before the delivered one is settled with it: withdrawing it does not bring them back."""
        self._set(case, sending=None, ack_due=0, answered_at=sent["at"],
                  spent=json.dumps(sorted({*json.loads(case["spent"]), *sent["seen"]})), **values)

    def _author_prefix(self, case: dict, selected: str | None) -> str:
        """A selector names a claimed message in this thread, never a Slack account."""
        channel, thread = case["channel"], case["thread_ts"]
        if selected is None and case["later"]:
            return ""
        trigger = selected or case["trigger_ts"] or thread
        if selected is not None or trigger != thread:
            if channel != sayd.SITE_INTAKE_CHANNEL or not self._store.site_owner_handoff_claimed(
                    (channel, thread, trigger)):
                return ""
        source = self._store.admission_provenance(channel, trigger)
        if (not source or not roles.is_content_message(source)
                or source["has_bot_id"] or source["has_app_id"] or source["has_bot_profile"]):
            return ""
        return sayd.staff_reply_prefix(channel, source["user"], self._routes, getattr(self._poster, "bot_user", ""))

    def _answer(self, case: dict, reply: dict, now: float) -> str | None:
        """Send the newest answer."""
        text = reply["text"]
        sent = {name: reply[name] for name in ("id", "at", "seen")}
        if text != "-":
            selected = None
            if text.startswith("["):
                match = re.fullmatch(r"\[([0-9]{10}\.[0-9]{6})\]\s+(.+)", text, re.DOTALL)
                if not match or match[2] == "-" or match[2].startswith("["):
                    return "неверный адресат ответа, нужен hh-reply: [время сообщения] текст"
                selected, text = match.groups()
            prefix = self._author_prefix(case, selected)
            if selected and not prefix:
                return "автор указанного сообщения в этой ветке не подтверждён"
            said = sayd.case_reply_text(text, case["channel"], self._routes)
            if said is not None:
                # The trusted comment author controls the words, never the Slack notification targets.
                said = prefix + re.sub(r"<(?=[@!])", "&lt;", said)
            if said is None or len(said) > sayd.CASE_REPLY_LIMIT:
                return f"ответ длиннее {sayd.CASE_REPLY_LIMIT} знаков, нужен короче"
            if case["later"]:
                said = f"{said}\n\n{LATER_TEXT}"
            self._set(case, sending=json.dumps(sent))
            try:
                # post(), not post_thread(): only it tells a refusal from an unknown outcome.
                self._poster.post(case["channel"], said, thread_ts=case["thread_ts"], block_id=f"hh-case-{sent['id']}")
            except Exception as exc:  # noqa: BLE001 - the next pass reads the thread
                log_exc(logger, "case reply", exc)
                refused = isinstance(exc, SlackPostRejected)
                self._record("case-reply-rejected" if refused else "case-reply-unknown", case)
                return SEND_WHY if refused else self._lasting(case, SEND_WHY, now)
        self._delivered(case, sent, state="closed", closed_at=now, seen_at=now)
        self._record("case-closed", case, posted=text != "-")
        return None

    def _late_ack(self, case: dict) -> None:
        """The first reply was refused, or said the issue was not filed yet; now it is. Owed until Slack
        took it; an unknown outcome is not repeated, nor one the thread already has."""
        try:
            arrived = self._poster.has_block(case["channel"], case["thread_ts"], sayd.CASE_ACK_BLOCK)
        except Exception as exc:  # noqa: BLE001 - nothing is known, nothing is said: the next pass asks again
            log_exc(logger, "case ack lookup", exc)
            self._record("case-thread-failed", case)
            return
        try:
            if not arrived:
                self._poster.post(case["channel"], ACK_LATE_TEXT, thread_ts=case["thread_ts"],
                                  block_id=sayd.CASE_ACK_BLOCK)
        except SlackPostRejected:
            self._record("case-ack-rejected", case)
            return
        except Exception as exc:  # noqa: BLE001 - the final answer still follows
            log_exc(logger, "case ack", exc)
            self._record("case-ack-failed", case)
        self._set(case, ack_due=0)

    # -- raising --------------------------------------------------------------
    def _raise(self, repo: str, rows: list[tuple[dict, str]], now: float) -> None:
        due = [(c, why) for c, why in rows
               if why != c["raised_why"] or now - (c["raised_at"] or 0.0) >= RAISE_EVERY_S]
        if not due or self._inbox is None:
            return
        lines, listed = [], []
        for case, why in due:
            if len(lines) + 2 > RAISE_LINES:
                break  # not listed, not marked: the next pass raises the rest
            listed.append((case, why))
            if case["issue"]:
                lines.append(f"- {repo}#{case['issue']}: {why}")
            else:
                lines += [f"- {why}:", sayd.message_link(case["channel"], case["thread_ts"])
                          or f"{case['channel']}/{case['thread_ts']}"]
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        # Each raising of a case is its own record: an equal text the coordinator closed must not swallow it.
        episodes = [f"{case['thread_ts']}/{case['raised_at']}" for case, _ in listed]
        sent = self._inbox.submit(inbox_mod.content_key("cases", repo, day, *lines, *episodes),
                                  f"H_H: жалобы ждут исполнителя, {repo.split('/')[1]}",
                                  [line for line in lines if line], drain_now=False)
        for case, why in listed:
            if sent:
                self._set(case, raised_at=now, raised_why=why)
                if case.get("words"):
                    self._store.settle_case_words(case["channel"], case["words"])
            self._record("case-raised" if sent else "case-raise-failed", case, why=why)

    def _repeat_word_acks(self, now: float) -> None:
        deadline = time.monotonic() + ACK_BUDGET_S
        for channel, thread_ts, ts, received in self._store.case_word_acks_due():
            if time.monotonic() > deadline:
                return  # the next pass starts with the ones tried longest ago
            if now - received < WORD_ACK_IN_FLIGHT_S:
                continue
            if not acknowledge_word(self._store, self._poster, channel, thread_ts, ts, now=now) \
                    and now - received > WORD_ACK_GIVE_UP_S:
                self._store.case_word_ack(channel, ts, done=True, now=now)
                self._audit.record("case-word-ack-given-up", channel=channel, thread_ts=thread_ts)

    def _set(self, case: dict, **values) -> None:
        self._store.case_set(case["channel"], case["thread_ts"], **values)
        case.update(values)

    def _record(self, kind: str, case: dict, **fields) -> None:
        if self._audit is not None:
            self._audit.record(kind, repo=case["repo"], issue=case["issue"], channel=case["channel"],
                               thread_ts=case["thread_ts"], **fields)
