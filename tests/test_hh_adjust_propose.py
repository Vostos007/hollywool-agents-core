"""propose-adjust: the model proposes, code posts and stores; nothing executes.

Given/When/Then per case; only Slack and the dispatcher are faked.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import dataclasses
import json

import pytest

from tools.hh import adjust, deny_hook, ops_registry, orchestrator, sayd
from tools.hh import store as store_mod

CUSTOMER = "11111111-2222-3333-4444-555555555555"
OP_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
THREAD = "1234567890.123456"
WORDS = ["propose-adjust", "--customer", CUSTOMER, "--points", "-548", "--reason", "error-fix"]


@dataclasses.dataclass
class FakePoster:
    posts: list = dataclasses.field(default_factory=list)
    fail: bool = False

    def post_proposal(self, channel, thread_ts, text, op_id, **style):
        if self.fail:
            raise RuntimeError("slack down")
        self.posts.append((channel, thread_ts, text))
        return f"1234567891.{len(self.posts):06d}"


@dataclasses.dataclass
class FakeOps:
    configured_value: bool = True
    lines: list = dataclasses.field(default_factory=list)

    def configured(self):
        return self.configured_value

    def ssh(self, line):
        self.lines.append(line)
        return {"exit": 0, "stdout": b"{}", "stderr": b"", "timeout": False}


class FakeAudit:
    def __init__(self):
        self.records = []

    def record(self, kind, **fields):
        self.records.append({"kind": kind, **fields})


def make_store(tmp_path, *, channel="C1", authority="task"):
    st = store_mod.Store(tmp_path / "state.db")
    st.open_turn("T1", "general", [[channel, THREAD, _HH_OWNER]], now="2026-11-01", authority=authority)
    return st


def propose(st, poster, ops=None, audit=None, words=WORDS):
    return sayd.handle_request(st, poster, _HH_OWNER, lambda _: {}, {"turn_id": "T1", "ops_argv": list(words)},
                               audit, "UBOT", ops or FakeOps())


# --- registry and hook: the model may propose, never adjust ------------------

def test_given_proposal_words_when_registry_validates_then_typed_spec_without_dispatcher_line():
    # Catches a proposal that would be sent to the dispatcher or audited with customer data.
    spec = ops_registry.validate(WORDS + ["--slot", "2", "--thread", THREAD])
    assert spec["line"] is None and spec["task_only"] is True
    assert spec["proposal"] == {"customer": CUSTOMER, "points": -548, "reason": "error-fix"}
    assert (spec["slot"], spec["thread"]) == (2, THREAD)
    assert CUSTOMER not in json.dumps(spec["audit"])


@pytest.mark.parametrize("words", [
    WORDS[:-1], WORDS + ["--thread"], WORDS + ["--thread", "123"], WORDS + ["--slot", "0"],
    WORDS + ["--thread", THREAD, "--slot", "1"], WORDS + ["--extra", "x"],
    WORDS[:4] + ["-5001"] + WORDS[5:], WORDS[:4] + ["0"] + WORDS[5:],
    WORDS[:6] + ["abc"], WORDS[:6] + ["a" * 201],
])
def test_given_off_contract_proposal_when_registry_validates_then_refused(words):
    # Catches over-cap amounts, short reasons and loose argument order.
    assert ops_registry.validate(words) is None


def test_given_adjust_itself_when_model_tries_any_shape_then_registry_and_hook_refuse():
    # Catches the money op becoming callable by the model.
    adjust_words = ["adjust", "--customer", CUSTOMER, "--points", "-5", "--reason", "ошибка заказа",
                    "--op-id", OP_ID, "--approver", _HH_OWNER]
    assert ops_registry.validate(adjust_words) is None
    assert "adjust" not in ops_registry.OP_NAMES
    command = "hh-ops " + " ".join(adjust_words[:6]) + ' "ошибка заказа" ' + " ".join(adjust_words[7:])
    for authority in ("task", "report"):
        assert deny_hook.decide("Bash", {"command": command}, authority) == "deny"
        assert "Bash(hh-ops adjust:*)" in orchestrator.denied_tools(authority)
        assert "Bash(hh-ops adjust:*)" in orchestrator.settings_for(authority)["permissions"]["deny"]


def test_given_proposal_command_when_hook_decides_then_task_only():
    # Catches a read-only author's turn creating a money proposal.
    command = f'hh-ops propose-adjust --customer {CUSTOMER} --points -548 --reason error-fix'
    assert deny_hook.decide("Bash", {"command": command}, "task") is None
    assert deny_hook.decide("Bash", {"command": command}, "report") == "deny"


# --- sayd: builds, posts, stores ----------------------------------------------

def test_given_task_turn_when_proposing_then_code_posts_template_and_stores_pending(tmp_path):
    # Catches a proposal that is not bound, not stored, or executes right away.
    st, poster, ops, audit = make_store(tmp_path), FakePoster(), FakeOps(), FakeAudit()
    answer = propose(st, poster, ops, audit)
    assert answer["ok"] is True and "баллы не менялись" in answer["note"]
    assert ops.lines == []
    (channel, thread_ts, text), = poster.posts
    assert (channel, thread_ts) == ("C1", THREAD)
    assert text.startswith("Списать 548 бонусов у клиента …5555, причина: исправление ошибки начисления.")
    (row,) = st.pending_adjust_proposals("C1", THREAD)
    assert f"Код операции {row['op_id'][:8]}." in text
    assert row["payload"] == {"customer": CUSTOMER, "points": -548, "reason": "error-fix"}
    assert row["proposal_ts"] == "1234567891.000001" and row["proposer_turn"] == "T1"
    assert row["expires_at"] - row["created_at"] == adjust.APPROVAL_TTL_S
    assert row["fingerprint"] == adjust.fingerprint(op_id=row["op_id"], channel="C1", thread_ts=THREAD, **row["payload"])
    assert st.turn_info("T1")["posts"] == 1
    serialized = json.dumps(audit.records, ensure_ascii=False)
    assert CUSTOMER not in serialized and adjust.REASONS["error-fix"] not in serialized
    assert any(r["kind"] == "adjust-propose" and r["op_id"] == row["op_id"] and r["reason"] == "error-fix"
               for r in audit.records)


def test_given_markup_and_phone_in_reason_when_proposing_then_refused_and_nothing_posted(tmp_path):
    # Catches model text pinging the channel or leaking a phone through the template.
    st, poster = make_store(tmp_path), FakePoster()
    words = WORDS[:6] + ["<!channel> звонил 89161234567"]
    assert propose(st, poster, words=words) == {"ok": False, "error": "bad-op"}
    assert poster.posts == [] and st.pending_adjust_proposals("C1", THREAD) == []


def test_given_report_turn_when_proposing_then_refused_without_post(tmp_path):
    # Catches the listener trusting the client instead of the turn authority.
    st, poster = make_store(tmp_path, authority="report"), FakePoster()
    assert propose(st, poster) == {"ok": False, "error": "authority"}
    assert poster.posts == [] and st.pending_adjust_proposals("C1", THREAD) == []


@pytest.mark.parametrize("channel,words", [
    ("D1", WORDS),                                   # DM: not a channel thread
    ("C1", WORDS + ["--thread", "1234567899.000001"]),  # thread nobody delivered
    ("C1", WORDS + ["--slot", "2"]),                 # slot out of range
])
def test_given_foreign_destination_when_proposing_then_refused(tmp_path, channel, words):
    # Catches a proposal landing where no approver context exists.
    st, poster = make_store(tmp_path, channel=channel), FakePoster()
    assert propose(st, poster, words=words) == {"ok": False, "error": "thread"}
    assert poster.posts == []


def test_given_delivered_complaint_thread_when_proposing_then_posted_and_bound_there(tmp_path):
    st, poster = make_store(tmp_path), FakePoster()
    st.record_turn_threads("T1", "C1", ["1234567800.000001"])
    assert propose(st, poster, words=WORDS + ["--thread", "1234567800.000001"])["ok"] is True
    assert poster.posts[0][1] == "1234567800.000001"
    assert len(st.pending_adjust_proposals("C1", "1234567800.000001")) == 1


def test_given_pending_proposal_when_new_one_in_same_thread_then_older_voided(tmp_path):
    # Catches two live proposals, where one «да» could approve the wrong one.
    st, poster, audit = make_store(tmp_path), FakePoster(), FakeAudit()
    propose(st, poster, audit=audit)
    first = st.pending_adjust_proposals("C1", THREAD)[0]["op_id"]
    propose(st, poster, audit=audit, words=WORDS[:4] + ["+100"] + WORDS[5:])
    (row,) = st.pending_adjust_proposals("C1", THREAD)
    assert row["op_id"] != first and row["payload"]["points"] == 100
    assert st.adjust_proposal(first)["state"] == "void"
    assert any(r["kind"] == "adjust-void" and r["op_id"] == first for r in audit.records)
    assert poster.posts[1][2].startswith("Начислить 100 бонусов клиенту …5555")


@pytest.mark.parametrize("ops,poster", [(FakeOps(configured_value=False), FakePoster()),
                                        (FakeOps(), FakePoster(fail=True))])
def test_given_unconfigured_ops_or_slack_failure_when_proposing_then_nothing_stored(tmp_path, ops, poster):
    # Catches a stored proposal that was never shown or can never execute.
    st = make_store(tmp_path)
    assert propose(st, poster, ops)["ok"] is False
    assert st.pending_adjust_proposals("C1", THREAD) == []
