"""Every Slack call guarded: on failure log the type only, raise a text-free SlackError."""
from __future__ import annotations

import logging
import re

from tools.hh import adjust
from tools.hh.ops_registry import UUID_RE
from tools.hh.safelog import log_exc

logger = logging.getLogger("hh")

ACK_TEXT = "Вижу ваше сообщение. Если непонятно, просто напишите сюда."
ACK_TEXTS = frozenset({ACK_TEXT, "Принял, работаю…"})  # readbacks of already posted acknowledgements
CHECKING_TEXT = "Проверяю, ответ будет здесь."
ACK_REACTION = "eyes"  # the quiet ack: a reaction on the triggering message
ALLOWED_REACTIONS = frozenset({ACK_REACTION})
REACTION_NAME_RE = re.compile(r'[a-z_+\-]{1,40}')
SLACK_DOWN_TEXT = "Не получилось ответить. Если непонятно, просто напишите сюда."


def unpack_replies(page) -> tuple[list, str | None]:
    """(messages, next cursor) from a Slack page, a (list, cursor) pair, or a bare list."""
    if isinstance(page, tuple) and len(page) == 2 and isinstance(page[0], list):
        cursor = page[1]
        return page[0], cursor if isinstance(cursor, str) and cursor else None
    if isinstance(page, dict):
        messages = page.get("messages") or []
        cursor = ((page.get("response_metadata") or {}).get("next_cursor")) or None
        if page.get('has_more') is True and not cursor:
            raise SlackError()
        return list(messages), cursor if isinstance(cursor, str) and cursor else None
    if isinstance(page, list):
        return page, None
    return [], None


class SlackError(Exception):
    """A Slack call failed. Carries no text by design: the type was logged where it happened.

    `code`, when set, is the Slack API error CODE — the `error` field of
    the API response (e.g. "thread_not_found") — and nothing else: never
    message text, never the request, never headers. Callers classify by
    the exact code only.
    """

    def __init__(self, code: str | None = None) -> None:
        super().__init__()  # no args: the exception itself never carries text
        self.code = code


class SlackPostRejected(SlackError):
    """The request did not reach Slack or Slack explicitly refused to post it."""


# Documented refusals of chat.postMessage. internal_error, fatal_error, service_unavailable and
# request_timeout are not here: after them the message may exist.
_POST_REJECTIONS = frozenset({
    "channel_not_found", "not_in_channel", "is_archived", "thread_not_found",
    "invalid_auth", "missing_scope", "no_text", "msg_too_long", "ratelimited",
    "restricted_action", "restricted_action_non_threadable_channel", "restricted_action_read_only_channel",
    "restricted_action_thread_locked", "restricted_action_thread_only_channel",
    "access_denied", "account_inactive", "no_permission", "not_allowed_token_type", "not_authed",
    "team_access_not_granted", "token_expired", "token_revoked",
    "invalid_arguments", "invalid_blocks", "invalid_blocks_format", "messages_tab_disabled", "msg_blocks_too_long",
})


def _api_error_code(exc: BaseException) -> str | None:
    """The `error` field of a Slack API error response, when exc is one.

    slack_sdk raises SlackApiError whose .response.data holds the API's
    answer; only the exact `error` code string is extracted here. Message
    text, headers and the request are never read or carried.
    """
    data = getattr(getattr(exc, "response", None), "data", None)
    if isinstance(data, dict):
        code = data.get("error")
        if isinstance(code, str) and code:
            return code
    return None


def guard_outgoing(text: str) -> str:
    # Lazy import avoids the sayd/SlackError import cycle; validate final chunks.
    from tools.hh.sayd import _mask_post_text
    return _mask_post_text(text)


def _is_ticket_notice(message: dict, bot_user: str, marker: str, mention: str) -> bool:
    if not isinstance(message, dict):
        raise SlackError()
    if message.get("user") != bot_user:
        return False
    text = message.get("text", "")
    if not isinstance(text, str):
        raise SlackError()
    if marker not in text.splitlines():
        return False
    blocks = message.get("blocks")
    if mention:
        if mention not in text:
            return False
    else:
        parts = [text]
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "section":
                    section = (block.get("text") or {}).get("text", "")
                    if isinstance(section, str):
                        parts.append(section)
        if any(re.search(r"<@[A-Z0-9]{2,}(?:\|[^>\r\n]+)?>", part) for part in parts):
            return False
    return isinstance(blocks, list) and any(
        isinstance(block, dict) and block.get("type") == "section" and block.get("block_id") == marker
        for block in blocks
    )


class Slack:
    """Thin guard over a slack_sdk WebClient (or a test fake with the same surface)."""

    def __init__(self, web, audit=None, *, bot_user: str = "") -> None:
        self.web = web
        self.audit = audit
        self.bot_user = bot_user

    def _style(self, style: dict) -> dict:
        if set(style) - {'username', 'icon_emoji'}:
            raise SlackError()
        return {key: guard_outgoing(value) for key, value in style.items()}

    def post_thread(self, channel: str, thread_ts: str, text: str, **style) -> str:
        return self._post_thread(channel, thread_ts, text, style)

    def post_ticket_notice(self, channel: str, thread_ts: str, text: str, marker: str) -> str:
        """Only the ticket failure handler can supply the marker and origin."""
        return self._post_thread(channel, thread_ts, text, {}, notice_marker=marker)

    def _post_thread(self, channel, thread_ts, text, style, *, notice_marker=None) -> str:
        try:
            kwargs = self._style(style)
            text = guard_outgoing(text)
            if notice_marker is not None:
                text = f"{text}\n{notice_marker}"
                # Plain model posts cannot set a section ID; Slack returns it with the reply.
                kwargs["blocks"] = [{"type": "section", "block_id": notice_marker,
                                     "text": {"type": "mrkdwn", "text": text}}]
            response = self.web.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, **kwargs)
            if response.get("ok") is False or not response["ts"]:
                raise SlackError()
            return response["ts"]
        except Exception as exc:  # noqa: BLE001 - Slack client may raise anything
            log_exc(logger, "chat.postMessage", exc)
            raise SlackError() from None

    def post(self, channel: str, text: str, thread_ts: str | None = None, *, block_id: str | None = None,
             **style) -> str:
        """Post into a thread when thread_ts is given, otherwise top-level (e.g. owner DM).

        block_id: an invisible identity of this message, for has_block() later.
        """
        try:
            kwargs = {"channel": channel, "text": guard_outgoing(text), **self._style(style)}
            if block_id is not None:
                kwargs["blocks"] = [{"type": "section", "block_id": block_id,
                                     "text": {"type": "mrkdwn", "text": kwargs["text"]}}]
        except Exception as exc:  # noqa: BLE001 - the post has not been attempted
            log_exc(logger, "chat.postMessage preparation", exc)
            raise SlackPostRejected() from None
        if thread_ts:
            kwargs["thread_ts"] = thread_ts
        try:
            response = self.web.chat_postMessage(**kwargs)
            if response.get("ok") is False:
                raise SlackError(code=response.get("error"))
            if not response["ts"]:
                raise SlackError()
            return response["ts"]
        except Exception as exc:  # noqa: BLE001 - Slack client may raise anything
            log_exc(logger, "chat.postMessage", exc)
            code = exc.code if isinstance(exc, SlackError) else _api_error_code(exc)
            if isinstance(code, str) and code in _POST_REJECTIONS:
                raise SlackPostRejected(code=code) from None
            raise SlackError() from None

    def post_proposal(self, channel: str, thread_ts: str, text: str, op_id: str, **style) -> str:
        """The two buttons are built here by code; their only value is the op_id."""
        try:
            if not isinstance(op_id, str) or not UUID_RE.fullmatch(op_id):
                raise ValueError("op_id")
            style = self._style(style)
            safe = guard_outgoing(text)
            response = self.web.chat_postMessage(channel=channel, thread_ts=thread_ts, text=safe,
                                                 blocks=adjust.proposal_blocks(safe, op_id), **style)
            return response["ts"]
        except Exception as exc:  # noqa: BLE001 - Slack client may raise anything
            log_exc(logger, "chat.postMessage", exc)
            raise SlackError() from None

    def update_proposal(self, channel: str, ts: str, text: str) -> None:
        """Replace a proposal with its fixed result: the buttons are gone for good."""
        try:
            safe = guard_outgoing(text)
            self.web.chat_update(channel=channel, ts=ts, text=safe, blocks=adjust.result_blocks(safe))
        except Exception as exc:  # noqa: BLE001
            log_exc(logger, "chat.update", exc)
            raise SlackError() from None

    def update(self, channel: str, ts: str, text: str) -> None:
        try:
            self.web.chat_update(channel=channel, ts=ts, text=guard_outgoing(text))
        except Exception as exc:  # noqa: BLE001
            log_exc(logger, "chat.update", exc)
            raise SlackError() from None

    def replies(self, channel: str, thread_ts: str, limit: int, cursor: str | None = None,
                oldest: str | None = None, latest: str | None = None) -> tuple[list[dict], str | None]:
        """One conversations.replies page. The next cursor is None on the last page.

        Slack returns the oldest page first. Callers walk `cursor` until it
        is empty, then keep the root and the newest messages themselves.
        With oldest/latest the page is bounded to a ts window: Slack excludes
        both bounds unless inclusive is passed, so the window is asked for
        inclusive and the caller drops ts == latest itself (day views are
        [start, end)).
        """
        try:
            kwargs = {"channel": channel, "ts": thread_ts, "limit": limit}
            if cursor:
                kwargs["cursor"] = cursor
            if oldest is not None and latest is not None:
                kwargs.update({"oldest": oldest, "latest": latest, "inclusive": True})
            response = self.web.conversations_replies(**kwargs)
            messages = response.get("messages")
            if response.get("ok") is False or not isinstance(messages, list):
                raise SlackError()
            next_cursor = (response.get("response_metadata") or {}).get("next_cursor")
            if next_cursor is not None and not isinstance(next_cursor, str):
                raise SlackError()
            if response.get("has_more") is True and not next_cursor:
                raise SlackError()
            return messages, next_cursor or None
        except Exception as exc:  # noqa: BLE001 - Slack client may raise anything
            log_exc(logger, "conversations.replies", exc)
            raise SlackError(code=_api_error_code(exc)) from None

    def has_block(self, channel: str, thread_ts: str, block_id: str) -> bool:
        """Did this bot's message with that block_id reach the thread? A partial read raises."""
        cursor, seen = None, set()
        while True:
            messages, cursor = self.replies(channel, thread_ts, limit=100, cursor=cursor)
            if any(message.get("user") == self.bot_user and any(
                    isinstance(block, dict) and block.get("block_id") == block_id
                    for block in message.get("blocks") or []) for message in messages):
                return True
            if cursor is None:
                return False
            if cursor in seen:
                raise SlackError()
            seen.add(cursor)

    def thread_has_ticket_notice(self, channel: str, thread_ts: str, marker: str, mention: str) -> bool:
        """Find a code-built notice from this bot. A partial read is not absence."""
        if not self.bot_user:
            raise SlackError()
        cursor = None
        seen = set()
        while True:
            messages, cursor = self.replies(channel, thread_ts, limit=100, cursor=cursor)
            if any(_is_ticket_notice(message, self.bot_user, marker, mention) for message in messages):
                return True
            if cursor is None:
                return False
            if cursor in seen:
                raise SlackError()
            seen.add(cursor)

    def history(self, channel: str, oldest: str, latest: str, limit: int, cursor: str | None = None) -> tuple[list[dict], str | None]:
        """One conversations.history page inside [oldest, latest] ts bounds.

        The day view (hh-read) walks this by cursor; like replies(), a page
        that claims has_more without a cursor is an error, not a silent end.
        Slack excludes BOTH bounds by default, so inclusive=True is always
        passed: a message at exactly `oldest` (midnight) must come back.
        The caller drops ts == latest itself, which yields [start, end).
        """
        try:
            kwargs = {"channel": channel, "oldest": oldest, "latest": latest, "limit": limit,
                      "inclusive": True}
            if cursor:
                kwargs["cursor"] = cursor
            response = self.web.conversations_history(**kwargs)
            messages = response.get("messages") or []
            next_cursor = ((response.get("response_metadata") or {}).get("next_cursor")) or None
            if response.get('has_more') is True and not next_cursor:
                raise SlackError()
            if not isinstance(next_cursor, str) or not next_cursor:
                next_cursor = None
            return list(messages), next_cursor
        except Exception as exc:  # noqa: BLE001 - Slack client may raise anything
            log_exc(logger, "conversations.history", exc)
            raise SlackError(code=_api_error_code(exc)) from None

    def member_channels(self, max_pages: int = 10) -> list[str]:
        """Channel ids the bot is a member of (users.conversations; watch mode catch-up).

        Needs channels:read (public) and groups:read (private). Ids only, no
        names or topics leave this method.
        """
        found: list[str] = []
        cursor = None
        try:
            for _ in range(max_pages):
                kwargs = {"types": "public_channel,private_channel", "exclude_archived": True,
                          "limit": 200}
                if cursor:
                    kwargs["cursor"] = cursor
                response = self.web.users_conversations(**kwargs)
                for channel in response.get("channels") or []:
                    if isinstance(channel, dict) and isinstance(channel.get("id"), str):
                        found.append(channel["id"])
                cursor = ((response.get("response_metadata") or {}).get("next_cursor")) or None
                if not cursor:
                    break
        except Exception as exc:  # noqa: BLE001 - Slack client may raise anything
            log_exc(logger, "users.conversations", exc)
            raise SlackError(code=_api_error_code(exc)) from None
        return found

    def add_reaction(self, channel: str, ts: str, name: str) -> None:
        """reactions.add on the triggering message; a missing scope raises SlackError."""
        if not isinstance(name, str) or not REACTION_NAME_RE.fullmatch(name) or name not in ALLOWED_REACTIONS:
            if self.audit is not None:
                self.audit.record('reaction-refused')
            raise SlackError()
        try:
            self.web.reactions_add(channel=channel, timestamp=ts, name=name)
        except Exception as exc:  # noqa: BLE001 - Slack client may raise anything
            if _api_error_code(exc) == "already_reacted":
                return  # an earlier try did arrive
            log_exc(logger, "reactions.add", exc)
            raise SlackError() from None

    def open_dm(self, user_id: str) -> str:
        try:
            response = self.web.conversations_open(users=user_id)
            return response["channel"]["id"]
        except Exception as exc:  # noqa: BLE001
            log_exc(logger, "conversations.open", exc)
            raise SlackError() from None
