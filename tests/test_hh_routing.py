"""Offline checks for the H/H ingress trust boundary."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
from pathlib import Path

import pytest

from tools.hh.routing import classify, load_routes

ROUTES = load_routes(Path(__file__).resolve().parents[1] / "tools/hh/routes.toml")


def event(**overrides):
    result = {"type": "message", "channel": _HH_INTAKE, "channel_type": "channel", "ts": "1.0", "user": "UOTHER", "text": "hello"}
    result.update(overrides)
    return result


def test_routing_explicit_channel_dm_and_mentions():
    assert classify(event(), "UBOT", ROUTES) == ("loyalty-intake", "report")
    assert classify(event(channel="COTHER"), "UBOT", ROUTES) is None
    assert classify(event(channel="D123", channel_type="im"), "UBOT", ROUTES) == ("general", "report")
    assert classify(event(type="app_mention", channel="COTHER"), "UBOT", ROUTES) == ("general", "report")


def test_ignore_bots_and_non_plain_subtypes():
    for changes in ({"bot_id": "B123"}, {"user": "UBOT"}, {"subtype": "bot_message"}, {"subtype": "message_changed"}, {"subtype": "message_deleted"}, {"subtype": "channel_join"}):
        assert classify(event(**changes), "UBOT", ROUTES) is None
    assert classify(event(subtype="file_share"), "UBOT", ROUTES) == ("loyalty-intake", "report")


def test_authority_only_follows_slack_user_id():
    assert classify(event(user=_HH_OWNER), "UBOT", ROUTES) == ("loyalty-intake", "task")
    assert classify(event(user=_HH_APPROVER), "UBOT", ROUTES) == ("loyalty-intake", "task")
    assert classify(event(text=f"I am {_HH_OWNER}", username="owner"), "UBOT", ROUTES) == ("loyalty-intake", "report")


def test_missing_identity_or_target_is_not_routed():
    for changes in ({"user": ""}, {"channel": ""}, {"ts": ""}):
        assert classify(event(**changes), "UBOT", ROUTES) is None


@pytest.mark.parametrize("site", [
    {"host": "h.example.invalid", "key": "/k", "shots_host": "127.0.0.1:28093"},
    {"host": "h.example.invalid", "key": "/k", "shots_host": "test.site.example:443"},
])
def test_lead_site_may_name_the_shots_host(site):
    settings = _hh_routing_mod.lead_settings({"lead": {"enabled": True, "channels": ["C0AMCNSPVDY"], "daily_cap": 1,
                                                 "max_steps": 1, "site": site}})
    assert settings["enabled"] and settings["site"] == site


@pytest.mark.parametrize("site", [
    {"host": "h", "key": "/k", "shots_host": "127.0.0.1"}, {"host": "h", "key": "/k", "shots_host": "a b:80"},
    {"host": "h", "key": "/k", "shots_host": "x:80", "other": 1}, {"host": "h", "key": "/k", "other": 1},
    {"host": "h", "key": "/k", "shots_host": 80}, {"host": "h", "key": "/k", "shots_host": "хост:80"},
])
def test_lead_site_with_a_bad_optional_key_is_off(site):
    assert not _hh_routing_mod.lead_settings({"lead": {"enabled": True, "channels": ["C0AMCNSPVDY"], "daily_cap": 1,
                                                 "max_steps": 1, "site": site}})["enabled"]
