"""Profile presentation and wrap-up wiring: style per profile, clean startup order."""
import pytest

from tools.hh import listener, routing
from pathlib import Path

ROUTES = routing.load_routes(Path(__file__).resolve().parents[1] / "tools/hh/routes.toml")


def test_profile_style_comes_from_routes():
    style = routing.profile_style(ROUTES, "loyalty-intake")
    assert style["username"].startswith("H_H")
    assert routing.profile_style(ROUTES, "unknown-profile") == {"username": "H_H"}


def test_main_refuses_to_start_without_tokens(monkeypatch):
    # Given the launcher did not inject the secrets
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    # When the listener starts
    # Then it exits before touching Slack, the lock or the state directory
    assert listener.main() == 2
