"""Offline persistence checks for code-bound points adjustments."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import concurrent.futures
import sqlite3

from tools.hh import adjust
from tools.hh.store import Store


def proposal(op_id="op-1"):
    payload = {"customer": "customer", "points": -5, "reason": "reason"}
    fingerprint = adjust.fingerprint(op_id=op_id, **payload, channel="C1", thread_ts="100.1")
    return {"op_id": op_id, "fingerprint": fingerprint, "payload": payload,
            "channel": "C1", "thread_ts": "100.1", "proposal_ts": "100.2", "proposer_turn": "turn",
            "created_at": 100.0, "expires_at": 1900.0}


def test_adjust_migration_preserves_existing_data_and_proposals_survive_restart(tmp_path):
    # Catches destructive schema migration and loss of an outstanding proposal.
    path = tmp_path / "state.db"
    store = Store(path)
    assert store.claim_event("old")
    store.create_adjust_proposal(proposal())
    reopened = Store(path)
    assert not reopened.claim_event("old")
    assert reopened.pending_adjust_proposals("C1", "100.1") == [proposal() | {"state": "pending", "approver": None, "result": None}]
    assert reopened.pending_adjust_proposals("C1", "other") == []


def test_only_one_concurrent_claim_can_execute(tmp_path):
    # Catches Slack redelivery or two processes executing the same operation.
    path = tmp_path / "state.db"
    first, second = Store(path), Store(path)
    first.create_adjust_proposal(proposal())
    def claim(store):
        return store.claim_adjust_execution("op-1", _HH_OWNER, channel="C1", proposal_ts="100.2", now=101.0)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(claim, (first, second)))
    assert sorted(outcomes) == [False, True]
    assert first.pending_adjust_proposals("C1", "100.1") == []


def test_ambiguous_thread_and_tampered_payload_refuse_claim(tmp_path):
    # Catches an ambiguous approval and a change to the approved amount.
    path = tmp_path / "state.db"
    store = Store(path)
    store.create_adjust_proposal(proposal())
    store.create_adjust_proposal(proposal("op-2"))
    assert not store.claim_adjust_execution("op-1", _HH_OWNER, channel="C1", proposal_ts="100.2", now=101.0)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE adjust_proposals SET state='void' WHERE op_id='op-2'")
        db.execute("UPDATE adjust_proposals SET payload=? WHERE op_id='op-1'", ('{"customer":"customer","points":99,"reason":"reason"}',))
    assert not store.claim_adjust_execution("op-1", _HH_OWNER, channel="C1", proposal_ts="100.2", now=101.0)


def test_expired_claim_never_executes(tmp_path):
    # Catches execution after the 30-minute approval window.
    store = Store(tmp_path / "state.db")
    store.create_adjust_proposal(proposal())
    assert not store.claim_adjust_execution("op-1", _HH_OWNER, channel="C1", proposal_ts="100.2", now=1900.0)
    with sqlite3.connect(tmp_path / "state.db") as db:
        assert db.execute("SELECT state FROM adjust_proposals").fetchone() == ("expired",)


def test_claim_from_another_channel_or_message_never_executes(tmp_path):
    # Catches a claim bound by op_id alone, without the proposal's channel and message.
    store = Store(tmp_path / "state.db")
    store.create_adjust_proposal(proposal())
    assert not store.claim_adjust_execution("op-1", _HH_OWNER, channel="C2", proposal_ts="100.2", now=101.0)
    assert not store.claim_adjust_execution("op-1", _HH_OWNER, channel="C1", proposal_ts="100.3", now=101.0)
    assert store.claim_adjust_execution("op-1", _HH_OWNER, channel="C1", proposal_ts="100.2", now=101.0)
