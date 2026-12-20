"""Roles module (enh-4b6492-noauto): pure pieces, offline tests only.

Covers role resolution, the cardinal list and authority matrix, intake and
relay config, the code-built action notice and the no-auto token gate.
Nothing here touches Slack.
"""
import pytest
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
from pathlib import Path

from tools.hh.hh_say import MAX_TEXT_CHARS
from tools.hh.reply import REPLY_LIMIT, split_reply
from tools.hh.roles import (
    CARDINAL_ACTIONS,
    DEFAULT_APPROVER_ID,
    DEFAULT_OWNER_ID,
    Role,
    action_notice_text,
    action_recipients,
    authority_for,
    extended_ids,
    intake_channels,
    is_intake_toplevel,
    message_link,
    owner_id,
    role_of,
)
from tools.hh.routing import ROUTES_FILE, load_routes

OWNER = _HH_OWNER
SVETLANA = _HH_APPROVER


def config(**overrides):
    base = {
        "roles": {"extended": [OWNER, SVETLANA], "owner": OWNER, "approver": SVETLANA},
        "relay": {"apps": []},
        "intake": {"channels": []},
    }
    base.update(overrides)
    return base


def event(**overrides):
    result = {"type": "message", "channel": _HH_INTAKE, "ts": "1.0", "user": "UOTHER", "text": "hello"}
    result.update(overrides)
    return result


# --- 1. Role resolution ------------------------------------------------------


def test_extended_and_limited_ids():
    """Given the shipped extended list, When any human id is resolved,
    Then owner and Svetlana are extended and everyone else is limited.

    Bug caught: an unknown id (a stranger, a typo) being treated as trusted
    and getting task authority.
    """
    assert role_of(event(user=OWNER), config()) == "extended"
    assert role_of(event(user=SVETLANA), config()) == "extended"
    assert role_of(event(user="UGUEST123"), config()) == "limited"
    assert role_of(event(user=""), config()) == "limited"
    assert role_of(event(), config()) == "limited"  # no user field at all


def test_bot_provenance_before_id_match():
    """Given an event carrying BOTH a trusted user id and bot/app provenance,
    When the role is resolved,
    Then provenance wins and the event is ignored.

    Bug caught: matching the id first would let a relay app riding an owner
    id speak with the owner's task authority.
    """
    assert role_of(event(user=OWNER, bot_id="BEVIL"), config()) == "ignored"
    assert role_of(event(user=SVETLANA, app_id="AEVIL"), config()) == "ignored"
    assert role_of(event(user=OWNER, bot_profile={"name": "relay"}), config()) == "ignored"


def test_bot_message_subtype_is_bot_provenance():
    f"""Given an event whose subtype marks app origin (Slack stamps
    `bot_message` on every chat.postMessage) and a trusted user id,
    When the role is resolved,
    Then the subtype is provenance and beats the id; human subtypes don't.

    Bug caught: `{{"user":"{_HH_OWNER}","subtype":"bot_message"}}` resolving as
    extended — an app-origin message speaking with the owner's authority.
    """
    assert role_of(event(user=OWNER, subtype="bot_message"), config()) == "ignored"
    assert role_of(event(user=SVETLANA, subtype="bot_message"), config()) == "ignored"
    # subtype + bot_id: a connector event stays ignored even when a stale
    # [relay].apps entry names it (PR-1a: connectors never reach triage,
    # regardless of any allowlist)
    relay_cfg = config(relay={"apps": ["BRELAY2"]})
    assert role_of(event(user=OWNER, subtype="bot_message", bot_id="BRELAY2"), relay_cfg) == "ignored"
    # Only human-authored message subtypes can retain user authority.
    for subtype in ("thread_broadcast", "file_share", "me_message"):
        assert role_of(event(user=OWNER, subtype=subtype), config()) == "extended"
    assert role_of(event(user=OWNER, subtype="message_changed"), config()) == "ignored"
    assert role_of(event(user="UGUEST123", subtype=["junk"]), config()) == "ignored"
    for marker in ("bot_id", "app_id", "bot_profile"):
        assert role_of(event(user=OWNER, **{marker: None}), config()) == "ignored"


def test_assistant_subtype_never_inherits_owner_authority():
    """Given an assistant event with the owner's id, When resolved, Then it is ignored."""
    assert role_of(event(user=OWNER, subtype="assistant_app_thread"), config()) == "ignored"


def test_future_subtype_never_inherits_owner_authority():
    """Given an unknown future subtype and the owner's id, When resolved, Then it is ignored."""
    assert role_of(event(user=OWNER, subtype="foo_bar"), config()) == "ignored"


def test_self_user_without_bot_marker_is_ignored():
    """Given our user id without a bot marker, When resolved, Then self is ignored."""
    cfg = config(roles={"extended": [OWNER], "self": [OWNER, "UHHBOT"]})
    assert role_of(event(user=OWNER), cfg) == "ignored"
    assert role_of(event(user="UHHBOT"), cfg) == "ignored"


def test_shipped_routes_toml_sections():
    """Given the routes.toml role sections, When read through the module,
    Then they carry exactly the owner-approved values.

    Bug caught: shipped config drifting from the owner decision (wrong id,
    relay or intake switched on by default).
    """
    shipped = load_routes(ROUTES_FILE)
    assert extended_ids(shipped) == frozenset({OWNER, SVETLANA})
    assert shipped["relay"]["apps"] == []  # dead list: must ship empty (PR-1a)
    assert intake_channels(shipped) == (_HH_INTAKE, _HH_SITE)
    assert owner_id(shipped) == OWNER
    assert "approval" not in shipped  # the approval state machine is gone


def test_loaded_intake_list_with_bad_entry_disables_both_channels(tmp_path):
    path = tmp_path / "routes.toml"
    path.write_text(
        f'[intake]\nchannels = ["{_HH_INTAKE}", "{_HH_SITE}", "broken"]\n',
        encoding="utf-8",
    )
    assert intake_channels(load_routes(path)) == ()


def test_own_bot_and_foreign_bot_ignored():
    """Given our own reply and another app's message, When resolved,
    Then both are ignored — no reply loop, no turn.

    Bug caught: the bot answering its own messages (or another bot's) forever.
    """
    assert role_of(event(bot_id="BSELF", user="UHHBOT", username="H_H"), config()) == "ignored"
    assert role_of(event(bot_id="BROBERT", username="Robert"), config()) == "ignored"


def test_connector_events_are_ignored_even_when_allowlisted():
    """Given a bot_id/app_id/bot_profile event, When its message arrives,
    Then the role is ignored — before triage, replies and enqueue, for every
    profile — even when a (now forbidden) [relay].apps entry names it.

    Bug this replaces (PR-1a, plan A6/S9): the old allowlist turned a
    connector post into a limited staff request, so an app could generate
    work and replies. Now no config can: a nonempty [relay].apps is a
    config error at load (see tests/test_hh_provenance.py).
    """
    relay_cfg = config(relay={"apps": ["BOPRELAY"]})
    assert role_of(event(bot_id="BOPRELAY"), relay_cfg) == "ignored"
    app_cfg = config(relay={"apps": ["AOPAPP"]})
    assert role_of(event(app_id="AOPAPP", user="UOP"), app_cfg) == "ignored"
    assert role_of(event(bot_profile={"name": "relay"}), relay_cfg) == "ignored"
    # an allowlist elsewhere in config must not widen other bots either
    assert role_of(event(bot_id="BROBERT"), relay_cfg) == "ignored"


def test_self_identity_beats_relay_allowlist():
    """Given our own ids declared in `[roles] self` AND listed in `[relay]
    apps`, When our own message arrives,
    Then self wins and the role is ignored — allowlisting our own bot must
    not turn it into a limited peer of itself.

    Bug caught: the own bot_id inside [relay].apps made the bot answer its
    own messages forever (a reply loop).
    """
    relay_cfg = config(
        relay={"apps": ["BSELFBOT", "BOPRELAY"]},
        roles={"extended": [OWNER, SVETLANA], "owner": OWNER, "approver": SVETLANA, "self": ["BSELFBOT", "ASELFAPP", "UHHBOT"]},
    )
    assert role_of(event(bot_id="BSELFBOT", user="UHHBOT"), relay_cfg) == "ignored"
    assert role_of(event(app_id="ASELFAPP", user="UHHBOT"), relay_cfg) == "ignored"
    # connector events are ignored with or without an allowlist entry;
    # foreign bots stay ignored
    assert role_of(event(bot_id="BOPRELAY"), relay_cfg) == "ignored"
    assert role_of(event(bot_id="BROBERT"), relay_cfg) == "ignored"


def test_fail_closed_on_missing_or_invalid_config():
    """Given missing or malformed config, When roles resolve,
    Then no human is extended, no bot is relayed, and nothing raises.

    Bug caught: a broken routes.toml widening rights (or crashing routing)
    instead of shrinking them.
    """
    assert role_of(event(user=OWNER), {}) == "limited"
    assert role_of(event(user=OWNER), None) == "limited"
    assert role_of(None, config()) == "limited"
    for broken in (
        {"roles": "extended"},
        {"roles": {"extended": []}},
        {"roles": {"extended": [OWNER, 123]}},
        {"roles": {"extended": ["short"]}},  # fails USER_ID_RE
        {"roles": {"extended": _HH_OWNER}},  # a string, not a list
    ):
        assert role_of(event(user=OWNER), config(**broken)) == "limited"
    assert role_of(event(bot_id="BOPRELAY"), config(relay={"apps": ["oops"]})) == "ignored"
    assert role_of(event(bot_id="B1"), config(relay={"apps": ["B1", 5]})) == "ignored"
    assert extended_ids(None) == frozenset()


# --- 2. Cardinal actions and authority ---------------------------------------


def test_cardinal_actions_single_list():
    """Given the cardinal list in code, When inspected,
    Then it is one non-empty tuple of unique phrases covering the owner's list.

    Bug caught: cardinal rules scattered across prompts/code drifting apart.
    """
    assert isinstance(CARDINAL_ACTIONS, tuple) and CARDINAL_ACTIONS
    assert len(set(CARDINAL_ACTIONS)) == len(CARDINAL_ACTIONS)
    assert all(isinstance(item, str) and item for item in CARDINAL_ACTIONS)
    joined = " ".join(CARDINAL_ACTIONS)
    for topic in ("код", "коммит", "PR", "данных", "настроек", "prod", "баллов", "клиентов"):
        assert topic in joined, f"cardinal list lost «{topic}»"


def test_authority_matrix():
    """Given a role, When authority is computed,
    Then extended is task and everything else — limited, ignored, unknown,
    garbage — is report, the read-only authority. There is no approval
    input: nothing a message says can upgrade a role.

    Bug caught: any «да elevates» path (the removed approved flag) or a
    garbage role value gaining task authority.
    """
    assert authority_for("extended") == "task"
    assert authority_for("limited") == "report"
    assert authority_for("ignored") == "report"
    assert authority_for(None) == "report"
    assert authority_for("hacker") == "report"
    assert authority_for(Role.LIMITED) == "report"


# --- 3. Intake config ---------------------------------------------------------


def test_intake_default_empty():
    """Given no [intake] section or an empty one, When a top-level channel is
    checked, Then intake is off everywhere.

    Bug caught: a default-on intake turning every untagged message in every
    routed channel into a request.
    """
    assert intake_channels({}) == ()
    assert intake_channels(config()) == ()
    assert is_intake_toplevel(_HH_INTAKE, config()) is False
    assert is_intake_toplevel(None, config()) is False
    assert is_intake_toplevel(123, config()) is False


def test_intake_valid_and_fail_closed():
    """Given a valid channel list, When checked, Then only listed channels
    intake; one bad entry or a duplicate rejects the whole list.

    Bug caught: a hand-edited list half-applying (typo'd channel silently
    on, duplicate row widening scope).
    """
    cfg = config(intake={"channels": [_HH_INTAKE]})
    assert intake_channels(cfg) == (_HH_INTAKE,)
    assert is_intake_toplevel(_HH_INTAKE, cfg) is True
    assert is_intake_toplevel("COTHER123", cfg) is False
    for broken in ({"channels": [_HH_INTAKE, "oops"]}, {"channels": [_HH_INTAKE, _HH_INTAKE]}, {"channels": [42]}, {"channels": _HH_INTAKE}):
        assert intake_channels(config(intake=broken)) == ()


# --- 4. Action notice (no-auto: nothing is ever executed on an approval) ------


def test_notice_tags_svetlana_only_never_the_owner():
    """Given a limited user's action ask, When the notice is built,
    Then the first line carries the literal mention of Svetlana ONLY (the
    owner is never mentioned, 17.12.2026), and no approval wording remains
    anywhere.

    Bug caught: the removed approval template («требуется твоё одобрение»)
    resurrecting, or the mention dropping out of the first line.
    """
    notice = action_notice_text(config(), _HH_INTAKE, "1730000000.123456")
    first_line = notice.splitlines()[0]
    assert first_line.startswith(f"<@{SVETLANA}>")
    assert OWNER not in notice
    assert "одобр" not in notice  # no approval wording at all
    assert f"https://slack.com/archives/{_HH_INTAKE}/p1730000000123456" in notice


def test_notice_ids_fall_back_to_builtin_defaults():
    """Given missing or invalid `[roles] approver`/`owner` ids, When the
    notice is built, Then it still mentions the built-in approver id
    (never the owner, 17.12.2026).

    Bug caught: a broken config paging nobody — the action ask sits unseen.
    """
    notice = action_notice_text({"roles": {"extended": [OWNER]}}, _HH_INTAKE, "1730000000.123456")
    assert f"<@{_HH_APPROVER}>" in notice and f"<@{_HH_OWNER}>" not in notice


def test_notice_is_fixed_text_mentions_and_link_only():
    """Given a limited user's action ask, When the notice is built,
    Then it is exactly the fixed text, the two trusted mentions and the
    permalink — no user-supplied text exists in it (Codex P2: Slack renders
    a URL from the request as a live clickable link, so even sanitised
    text must not be quoted; junk channel/ts just drops the link line).

    Bug caught (c6fd686): the notice quoted a "sanitised" request summary —
    the URL survived sanitisation and would render live in the thread.
    """
    notice = action_notice_text(config(), _HH_INTAKE, "1730000000.123456")
    blocks = notice.split("\n\n")
    assert blocks[0].startswith(f"<@{SVETLANA}>")
    assert len(blocks) == 3  # mentions+ask, fixed no-auto line, permalink
    assert notice.count("<@") == 1  # only the template's own approver mention
    assert "<!" not in notice
    assert f"https://slack.com/archives/{_HH_INTAKE}/p1730000000123456" in blocks[-1]
    without_link = action_notice_text(config(), None, None)
    assert without_link.startswith(f"<@{SVETLANA}>")
    assert "slack.com" not in without_link


def test_notice_survives_hh_say_cap_and_reply_split():
    """Given the notice goes through hh-say's char cap and reply.py's split,
    When the message is clipped and split,
    Then both mentions are still in the first part.

    Bug caught: a template edit moving the mentions past the first line —
    the fixed notice is short today, but any future split or clip would
    otherwise cut Svetlana out of the message. Constants imported
    read-only.
    """
    notice = action_notice_text(config(), _HH_INTAKE, "1730000000.123456")
    first_line = notice.splitlines()[0]
    assert f"<@{SVETLANA}>" in first_line  # the mentions live in the first line
    assert len(first_line) < REPLY_LIMIT  # …and can never fall out of part 0
    capped = notice[:MAX_TEXT_CHARS]
    parts = split_reply(capped, REPLY_LIMIT)
    assert f"<@{SVETLANA}>" in parts[0]
    # the same real splitter, forced to actually split: mentions still first
    assert len(split_reply(capped, 100)) > 1
    assert f"<@{SVETLANA}>" in split_reply(capped, 100)[0]


def test_message_link_format_and_junk():
    """Given a channel and ts, When the permalink is built,
    Then it is the standard archives/p-format; junk yields "" (no raise).

    Bug caught: a malformed link breaking the notice or leaking user text.
    """
    assert message_link(_HH_INTAKE, "1730000000.123456") == f"https://slack.com/archives/{_HH_INTAKE}/p1730000000123456"
    assert message_link(None, "1730000000.123456") == ""
    assert message_link("oops", "1730000000.123456") == ""
    assert message_link(_HH_INTAKE, None) == ""
    assert message_link(_HH_INTAKE, "not-a-ts") == ""


def test_action_notice_recipients_exclude_the_owner():
    """Готовые/одобрительные уведомления адресуют ТОЛЬКО согласователя
    (Светлану); id владельца не получатель ни в одном конфиге, включая битый
    (решение владельца 17.12.2026)."""
    assert action_recipients(config()["roles"]) == (SVETLANA,)
    # a custom approver passes through
    assert action_recipients({"roles": {"owner": OWNER, "approver": "UAPPROVER1"}}) == ("UAPPROVER1",)
    # a misconfigured approver equal to the owner falls back to the built-in approver
    assert action_recipients({"roles": {"owner": OWNER, "approver": OWNER}}) == (DEFAULT_APPROVER_ID,)
    # the owner id AS the built-in approver too: no safe recipient at all
    assert action_recipients({"roles": {"owner": DEFAULT_APPROVER_ID,
                                        "approver": DEFAULT_APPROVER_ID}}) == ()
    # nothing valid: nobody is DM'd, the caller records the miss (covered above);
    # a broken config falls back to the built-in approver, never to the owner
    assert action_recipients({"roles": {"owner": "", "approver": ""}}) == (DEFAULT_APPROVER_ID,)
    assert action_recipients({}) == (DEFAULT_APPROVER_ID,)


@pytest.mark.parametrize("body", [
    '[roles]\nowner = "bad-id"\napprover = "UTESTAPPR1"\nsite_intake_channel = "C0TESTSITE1"\n[task_author_names]\n[security]\nextra_denied_hosts = ["example-prod"]\n',
    '[roles]\nowner = "UTESTOWNER1"\napprover = "not-a-user"\nsite_intake_channel = "C0TESTSITE1"\n[task_author_names]\n[security]\nextra_denied_hosts = ["example-prod"]\n',
    '[roles]\nowner = "UTESTOWNER1"\napprover = "UTESTAPPR1"\nsite_intake_channel = "badchan"\n[task_author_names]\n[security]\nextra_denied_hosts = ["example-prod"]\n',
    '[roles]\nowner = "UTESTOWNER1"\napprover = "UTESTAPPR1"\nsite_intake_channel = "C0TESTSITE1"\n[task_author_names]\n[security]\nextra_denied_hosts = []\n',
])
def test_load_fallback_ids_fails_closed_on_invalid_ids_or_empty_hosts(tmp_path, body):
    cfg = tmp_path / "fallback_ids.toml"
    cfg.write_text(body, encoding="utf-8")
    with pytest.raises(RuntimeError):
        from tools.hh import roles as _roles_mod
        _roles_mod._load_fallback_ids(cfg)
