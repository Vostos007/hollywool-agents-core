"""A click binds to exactly one stored, still-pending proposal message (PR-C round 7).

Each test names the bug it catches. Same harness as test_hh_adjust_approval:
real sayd, Slack guard, listener, approvals and store; the Slack Web API and
the dispatcher are fakes.
"""
import concurrent.futures
import shlex
import threading
import uuid

import pytest

from tools.hh import approvals as approvals_mod, listener
from tools.hh import store as store_mod
from test_hh_adjust_approval import (APPROVE, BOT, CANCEL, CUSTOMER, ILYA, PROPOSAL_TS, STAFF, SVETLANA, THREAD,
                                     WORDS, make_world, nothing_happened, propose)
from test_hh_listener import ROUTES

OTHER_THREAD = "1234567800.000001"


def only_pending(world, thread=THREAD):
    (row,) = world.st.pending_adjust_proposals("C1", thread)
    return row


def propose_words(world, words):
    return propose((world.st, world.slack, world.ops, world.audit), words)


def propose_points(world, points):
    return propose_words(world, WORDS[:4] + [points] + WORDS[5:])


# --- a click is bound to its own message and op ------------------------------------------

def test_given_click_carrying_another_proposals_op_id_when_handled_then_nothing(tmp_path):
    # Catches a forged button value moving a click from one proposal message to another op.
    world = make_world(tmp_path)
    world.st.record_turn_threads("T1", "C1", [OTHER_THREAD])
    assert propose_words(world, WORDS + ["--thread", OTHER_THREAD])["ok"] is True
    other = only_pending(world, OTHER_THREAD)
    for value in (other["op_id"], str(uuid.uuid4())):
        assert world.click(ILYA, value=value) == "adjust-refused"
        assert world.click(ILYA, message_ts=other["proposal_ts"], value=world.op_id) == "adjust-refused"
    nothing_happened(world)
    assert world.state(other["op_id"]) == "pending"


@pytest.mark.parametrize("field,value", [
    ("channel", "C2"),                        # same message ts, another channel
    ("message_ts", "1234567891.000002"),      # same op_id, another message
])
def test_given_click_from_another_channel_or_message_when_handled_then_nothing(tmp_path, field, value):
    # Catches a click accepted by op_id alone, without its proposal message.
    world = make_world(tmp_path)
    payload = world.payload(ILYA)
    if field == "channel":
        payload["channel"]["id"] = payload["container"]["channel_id"] = value
    else:
        payload["container"]["message_ts"] = value
    assert world.eng.handle_interactive("I1", payload) == "adjust-refused"
    nothing_happened(world)


@pytest.mark.parametrize("change", [
    lambda p: p.update(type="view_submission"),
    lambda p: p["actions"].append(dict(p["actions"][0])),
    lambda p: p["actions"][0].update(action_id="hh-adjust-approve-all"),
    lambda p: p["container"].update(is_ephemeral=True),
    lambda p: p["container"].update(type="view"),
    lambda p: p["user"].update(id="ILYA"),
])
def test_given_malformed_interactive_payload_when_handled_then_ignored(tmp_path, change):
    # Catches an unexpected payload shape being read as a click.
    world = make_world(tmp_path)
    payload = world.payload(ILYA)
    change(payload)
    assert world.eng.handle_interactive("I1", payload) == "ignored"
    nothing_happened(world)


def test_given_listener_without_approvals_when_interactive_arrives_then_ignored(tmp_path):
    # Catches a click executing when the approval gate is not wired.
    world = make_world(tmp_path)
    world.eng.approvals = None
    assert world.eng.handle_interactive("I1", world.payload(ILYA)) == "ignored"
    nothing_happened(world)


# --- one live proposal per thread ------------------------------------------------------------

def test_given_old_proposal_a_and_pending_b_when_confirm_on_a_then_nothing_and_b_still_executes(tmp_path):
    # Catches a click on a superseded proposal approving it, or approving whichever is pending now.
    world = make_world(tmp_path)
    assert propose_points(world, "+100")["ok"] is True
    b = only_pending(world)
    assert world.click(ILYA) == "adjust-refused"
    nothing_happened(world, "void")
    assert world.state(b["op_id"]) == "pending"
    assert world.click(ILYA, message_ts=b["proposal_ts"]) == "adjust-executed"
    assert len(world.ops.lines) == 1 and b["op_id"] in world.ops.lines[0] and "--points 100" in world.ops.lines[0]


def test_given_clicks_while_b_is_being_posted_when_handled_then_neither_a_nor_b_executes(tmp_path):
    # Catches a click on A (already void) or on B (not yet stored with its ts) executing anything.
    world = make_world(tmp_path)
    real_post, seen = world.web.chat_postMessage, []

    def post_then_click(**kwargs):
        response = real_post(**kwargs)
        seen.append(world.click(ILYA, message_ts=PROPOSAL_TS))
        seen.append(world.click(SVETLANA, message_ts=response["ts"]))
        return response

    world.web.chat_postMessage = post_then_click
    assert propose_points(world, "+100")["ok"] is True
    world.web.chat_postMessage = real_post
    assert seen == ["adjust-refused", "adjust-refused"]
    nothing_happened(world, "void")
    b = only_pending(world)
    assert world.click(SVETLANA, message_ts=b["proposal_ts"]) == "adjust-executed"
    assert len(world.ops.lines) == 1 and b["op_id"] in world.ops.lines[0]


def test_given_cancel_on_old_proposal_when_b_pending_then_b_untouched(tmp_path):
    # Catches «Отменить» on one message voiding another proposal.
    world = make_world(tmp_path)
    propose_points(world, "+100")
    b = only_pending(world)
    assert world.click(SVETLANA, CANCEL) == "adjust-refused"
    assert world.state(b["op_id"]) == "pending"


# --- exactly once ----------------------------------------------------------------------------

def test_given_executed_when_same_envelope_or_double_click_or_second_approver_then_single_execution(tmp_path):
    # Catches Slack redelivery or a second click executing twice.
    world = make_world(tmp_path)
    assert world.click(ILYA, envelope_id="I-A") == "adjust-executed"
    assert world.click(ILYA, envelope_id="I-A") == "adjust-refused"
    assert world.click(ILYA) == "adjust-refused"
    assert world.click(SVETLANA) == "adjust-refused"
    assert world.click(SVETLANA, CANCEL) == "adjust-refused"
    assert len(world.ops.lines) == 1 and world.state() == "succeeded"


def test_given_two_listener_processes_on_one_state_file_when_both_clicked_then_exactly_one_execution(tmp_path):
    # Catches a claim that is atomic only inside one process (per-connection lock, no sqlite transaction).
    world = make_world(tmp_path)
    barrier = threading.Barrier(2, timeout=5)

    class RacingStore(store_mod.Store):
        def claim_adjust_execution(self, *args, **kwargs):
            barrier.wait()
            return super().claim_adjust_execution(*args, **kwargs)

    engines = []
    for _ in range(2):
        st = RacingStore(tmp_path / "state.db")
        gate = approvals_mod.Approvals(store=st, poster=world.slack, audit=world.audit, routes=ROUTES, bot_user=BOT,
                                       ops=world.ops)
        engines.append(listener.Listener(routes=ROUTES, bot_user=BOT, owner_id=ILYA, store=st, audit=world.audit,
                                         poster=world.slack, turn_runner=world.runner, day=lambda: "2026-11-01",
                                         approvals=gate))
    payloads = [world.payload(ILYA), world.payload(SVETLANA)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        decisions = list(pool.map(lambda n: engines[n].handle_interactive(f"R{n}", payloads[n]), range(2)))
    assert sorted(decisions) == ["adjust-executed", "adjust-refused"]
    assert len(world.ops.lines) == 1 and world.state() == "succeeded"


# --- text and reactions never approve ---------------------------------------------------------

def test_given_staff_da_or_approver_da_in_thread_when_clicked_later_then_only_the_click_executes(tmp_path):
    # Catches thread text steering or blocking the button: only the click decides.
    world = make_world(tmp_path)
    world.message(STAFF, "нет", "1234567892.000001")
    world.message(ILYA, "да", "1234567892.000002")
    world.message(SVETLANA, "отмена", "1234567892.000003")
    nothing_happened(world)
    assert world.click(ILYA) == "adjust-executed"


# --- reason codes ------------------------------------------------------------------------------

def propose_reason(world, reason):
    return propose_words(world, WORDS[:6] + [reason])


@pytest.mark.parametrize("reason", [
    "возврат: test@example.invalid, секрет TEST_SECRET_CANARY",  # PII and a secret in free text
    "ошибка заказа",                                             # any free text
    "GOODWILL", "goodwill ", "goodwill\n",                       # near-miss codes
])
def test_given_free_text_or_unknown_reason_when_proposing_then_refused_and_nothing_posted(tmp_path, reason):
    # Catches model-written reason text (email, secret, phone) reaching Slack and the audit.
    world = make_world(tmp_path)
    posts = list(world.web.posts())
    assert propose_reason(world, reason) == {"ok": False, "error": "bad-op"}
    assert world.web.posts() == posts
    assert only_pending(world)["op_id"] == world.op_id


@pytest.mark.parametrize("code,wording", [
    ("till-spend-missing", "списание на кассе не отразилось в бонусах"),
    ("duplicate-earn", "повторное начисление"),
    ("goodwill", "компенсация клиенту"),
    ("error-fix", "исправление ошибки начисления"),
])
def test_given_reason_code_when_proposed_and_clicked_then_slack_and_dispatcher_carry_only_fixed_wording(
        tmp_path, code, wording):
    # Catches a code shown raw, an unbound reason, or a reason that differs between Slack and execution.
    world = make_world(tmp_path)
    assert propose_reason(world, code)["ok"] is True
    text = world.web.posts()[-1]["text"]
    assert f", причина: {wording}. Код операции" in text and code not in text
    row = only_pending(world)
    assert row["payload"]["reason"] == code
    assert any(kind == "adjust-propose" and fields.get("reason") == code for kind, fields in world.audit.records)
    assert world.click(ILYA, message_ts=row["proposal_ts"]) == "adjust-executed"
    (line,) = world.ops.lines
    assert shlex.split(line)[5:7] == ["--reason", wording]
    assert CUSTOMER in line and APPROVE not in line
