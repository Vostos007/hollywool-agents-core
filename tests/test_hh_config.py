"""Secrets boundary: tokens come only from the environment, stripped, never echoed.

Given the launcher injects SLACK_BOT_TOKEN/SLACK_APP_TOKEN via hw-secrets,
When the listener reads them,
Then values are stripped, validated by prefix, and children never see prod-side secrets.
Fake token in tests is assembled from pieces at import time: the scanner forbids token-shaped literals.
"""
import os

import pytest

from tools.hh import config
from hh_fakes import FAKE_APP, FAKE_BOT


def test_token_with_trailing_newline_is_stripped(monkeypatch):
    # Given the launcher passed a token with a stray newline (the leak that started this rule)
    monkeypatch.setenv("SLACK_BOT_TOKEN", FAKE_BOT + "\n")
    monkeypatch.setenv("SLACK_APP_TOKEN", "  " + FAKE_APP + "\n")
    # When tokens are read
    # Then they are stripped and usable
    assert config.bot_token() == FAKE_BOT
    assert config.app_token() == FAKE_APP


def test_missing_or_wrong_prefix_token_raises_named_error(monkeypatch):
    # Given a required secret is absent or malformed
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    with pytest.raises(config.SecretError):
        config.bot_token()
    monkeypatch.setenv("SLACK_BOT_TOKEN", "ghp-not-a-slack-token")
    with pytest.raises(config.SecretError):
        config.bot_token()


def test_app_token_must_be_xapp_not_a_bot_or_user_token(monkeypatch):
    # Finding B5: Socket Mode requires an app token, not a bot or user token.
    monkeypatch.setenv("SLACK_BOT_TOKEN", FAKE_BOT)
    for wrong in (FAKE_BOT, "xo" "xp-user-FAKE"):
        monkeypatch.setenv("SLACK_APP_TOKEN", wrong)
        with pytest.raises(config.SecretError):
            config.app_token()
    monkeypatch.setenv("SLACK_APP_TOKEN", FAKE_APP)
    assert config.app_token() == FAKE_APP


def test_child_env_never_carries_app_token_or_prod_gate():
    # Given the listener process legitimately holds both tokens and the prod gate
    base = {"SLACK_BOT_TOKEN": FAKE_BOT, "SLACK_APP_TOKEN": FAKE_APP, "HW_SECRETS_ALLOW_PROD": "1", "PATH": "/bin"}
    # When an environment is built for a child (claude orchestrator, hh-say helper)
    env = config.child_env(base)
    # Then the child never gets the app token, the prod gate, or any Slack token:
    # hh-say reads the bot token from a 0600 runtime file instead.
    assert "SLACK_APP_TOKEN" not in env
    assert "HW_SECRETS_ALLOW_PROD" not in env
    assert "SLACK_BOT_TOKEN" not in env
    assert env["PATH"] == "/bin"


def test_no_token_file_helpers_remain(tmp_path):
    # Finding A3: hh-say needs no token at all, so config has no file helpers
    # to leave tokens on disk under the child's readable paths.
    assert not hasattr(config, "write_token_file")
    assert not hasattr(config, "read_token_file")


def test_error_text_never_carries_the_value(monkeypatch):
    # Given a malformed token
    monkeypatch.setenv("SLACK_BOT_TOKEN", FAKE_BOT + " more")
    # When reading raises
    with pytest.raises(config.SecretError) as excinfo:
        config.bot_token()
    # Then the message names the variable, never the value
    assert FAKE_BOT not in str(excinfo.value)
    assert "SLACK_BOT_TOKEN" in str(excinfo.value)
