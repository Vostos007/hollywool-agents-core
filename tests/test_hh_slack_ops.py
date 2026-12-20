"""Slack operations boundary: every call is guarded, errors never leak text."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import logging
import types

import pytest

from tools.hh import slack_ops

FAKE_BOT = "xo" "xb-test-FAKE"


class FakeWeb:
    def __init__(self, *, fail_on=None, reply_ts="1.5", api_error=None):
        self.fail_on = fail_on or set()
        self.calls = []
        self.reply_ts = reply_ts
        self.api_error = api_error  # code of the API error a failure should raise

    def _maybe_fail(self, method, **kwargs):
        self.calls.append((method, kwargs))
        if method in self.fail_on:
            if self.api_error is not None:
                raise FakeApiError(self.api_error)
            raise RuntimeError(f"Slack request failed, header: {FAKE_BOT}")

    def chat_postMessage(self, *, channel, text=None, thread_ts=None, username=None, icon_emoji=None):
        kwargs = {"channel": channel, "text": text}
        kwargs.update({k: v for k, v in (("thread_ts", thread_ts), ("username", username),
                                         ("icon_emoji", icon_emoji)) if v is not None})
        self._maybe_fail("chat.postMessage", **kwargs)
        return {"ts": self.reply_ts}

    def chat_update(self, *, channel, ts, text=None):
        self._maybe_fail("chat.update", channel=channel, ts=ts, text=text)
        return {"ts": self.reply_ts}

    def conversations_replies(self, *, channel, ts, limit=None, cursor=None, oldest=None, latest=None, inclusive=None):
        kwargs = {"channel": channel, "ts": ts, "limit": limit}
        kwargs.update({k: v for k, v in (("cursor", cursor), ("oldest", oldest),
                                          ("latest", latest), ("inclusive", inclusive)) if v is not None})
        self._maybe_fail("conversations.replies", **kwargs)
        return {"messages": [{"user": "U1", "text": "раньше", "ts": "0.9"}]}

    def conversations_history(self, *, channel, oldest, latest, limit=None, cursor=None, inclusive=None):
        kwargs = {"channel": channel, "oldest": oldest, "latest": latest, "limit": limit}
        kwargs.update({k: v for k, v in (("cursor", cursor), ("inclusive", inclusive)) if v is not None})
        self._maybe_fail("conversations.history", **kwargs)
        return {"messages": [{"user": "U1", "text": "раньше", "ts": "0.9"}]}

    def conversations_open(self, *, users=None):
        self._maybe_fail("conversations.open", users=users)
        return {"channel": {"id": "DOWNER"}}


class FakeApiError(Exception):
    """The slack_sdk.errors.SlackApiError shape: .response.data["error"] is the code.

    The message text is hostile on purpose (it carries the fake token): the
    adapter must log the type only and never let the text surface.
    """

    def __init__(self, code):
        super().__init__(f"Slack request failed, header: {FAKE_BOT}")
        self.response = types.SimpleNamespace(data={"ok": False, "error": code})


def test_post_thread_targets_channel_and_thread():
    ops = slack_ops.Slack(FakeWeb())
    ts = ops.post_thread("C1", "1.0", "Принял, работаю…", username="H_H", icon_emoji=":hammer:")
    assert ts == "1.5"
    web = ops.web
    method, kwargs = web.calls[-1]
    assert method == "chat.postMessage"
    assert kwargs["channel"] == "C1" and kwargs["thread_ts"] == "1.0"
    assert kwargs["username"] == "H_H" and kwargs["icon_emoji"] == ":hammer:"


def test_api_error_raises_type_only_and_never_the_token(caplog):
    # Given Slack itself fails with an exception whose text carries the bot token
    web = FakeWeb(fail_on={"chat.postMessage"})
    ops = slack_ops.Slack(web)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(slack_ops.SlackError):
            ops.post_thread("C1", "1.0", "текст")
    # Then the log has the failure and the type, but neither the token nor the message
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "chat.postMessage failed: RuntimeError" in joined
    assert FAKE_BOT not in joined
    assert "header" not in joined
    assert "Traceback" not in caplog.text


def test_error_message_is_carryable_without_text():
    # Given a SlackError escapes to the user-facing layer
    # Then it is safe to catch and report: no exception text anywhere
    web = FakeWeb(fail_on={"chat.update"})
    ops = slack_ops.Slack(web)
    with pytest.raises(slack_ops.SlackError) as excinfo:
        ops.update("C1", "1.5", "ответ")
    assert not str(excinfo.value)


def test_replies_fetches_the_thread_not_the_channel_history():
    # Finding C14: thread context comes from conversations.replies of the thread.
    ops = slack_ops.Slack(FakeWeb())
    messages, cursor = ops.replies("C1", "1.0", 10)
    assert cursor is None
    assert messages[0]["text"] == "раньше"
    method, kwargs = ops.web.calls[-1]
    assert method == "conversations.replies"
    assert kwargs == {"channel": "C1", "ts": "1.0", "limit": 10}


def test_replies_forwards_the_cursor_and_returns_the_next_one():
    # Bug caught: a single oldest page hid the latest messages of a long thread.
    class Paged(FakeWeb):
        def conversations_replies(self, *, channel, ts, limit=None, cursor=None):
            kwargs = {"channel": channel, "ts": ts, "limit": limit, "cursor": cursor}
            self._maybe_fail("conversations.replies", **kwargs)
            return {"messages": [{"text": "позже", "ts": "9"}], "response_metadata": {"next_cursor": "abc"}}

    ops = slack_ops.Slack(Paged())
    messages, cursor = ops.replies("C1", "1.0", 35, "page-1")
    assert messages[0]["text"] == "позже" and cursor == "abc"
    assert ops.web.calls[-1][1]["cursor"] == "page-1"


def test_open_dm_resolves_owner_channel():
    ops = slack_ops.Slack(FakeWeb())
    assert ops.open_dm(_HH_OWNER) == "DOWNER"


def test_post_without_thread_ts_is_top_level():
    web = FakeWeb(reply_ts="2.0")
    ops = slack_ops.Slack(web)
    assert ops.post("DOWNER", "итог дня") == "2.0"
    assert web.calls[-1] == ("chat.postMessage", {"channel": "DOWNER", "text": "итог дня"})


@pytest.mark.parametrize("method,kwargs", [
    ("chat_postMessage", {"channel": "C1", "unknown": True}),
    ("chat_update", {"channel": "C1", "ts": "1", "unknown": True}),
    ("conversations_replies", {"channel": "C1", "ts": "1", "unknown": True}),
    ("conversations_open", {"unknown": True}),
])
def test_fake_rejects_unexpected_argument_names(method, kwargs):
    with pytest.raises(TypeError):
        getattr(FakeWeb(), method)(**kwargs)


# --- r5-A: the Slack error code must ride on SlackError ----------------------


def test_replies_api_error_carries_the_code_never_text(caplog):
    # P1 (r5-A): the adapter raised a bare SlackError(), so a caller could
    # never see that Slack answered thread_not_found. The error CODE (the
    # `error` field of the API response) must ride on SlackError.code.
    web = FakeWeb(fail_on={"conversations.replies"}, api_error="thread_not_found")
    ops = slack_ops.Slack(web)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(slack_ops.SlackError) as excinfo:
            ops.replies("C1", "1.0", 10)
    # Then the code is carried, and neither it nor any text leaked.
    assert excinfo.value.code == "thread_not_found"
    assert not str(excinfo.value)
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "conversations.replies failed: FakeApiError" in joined
    assert FAKE_BOT not in joined and "thread_not_found" not in joined
    assert "Traceback" not in caplog.text


def test_history_api_error_carries_the_code_never_text(caplog):
    web = FakeWeb(fail_on={"conversations.history"}, api_error="ratelimited")
    ops = slack_ops.Slack(web)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(slack_ops.SlackError) as excinfo:
            ops.history("C1", "0.0", "9.9", 10)
    assert excinfo.value.code == "ratelimited"
    assert not str(excinfo.value)
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "conversations.history failed: FakeApiError" in joined
    assert FAKE_BOT not in joined and "ratelimited" not in joined


def test_non_api_failure_carries_no_code(caplog):
    # A transport-level failure has no API response behind it: no code.
    web = FakeWeb(fail_on={"conversations.replies"})
    ops = slack_ops.Slack(web)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(slack_ops.SlackError) as excinfo:
            ops.replies("C1", "1.0", 10)
    assert excinfo.value.code is None
    assert not str(excinfo.value)
