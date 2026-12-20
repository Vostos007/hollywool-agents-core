"""Offline contract tests for the proposed adjustment payload."""

from tools.hh import adjust

CUSTOMER = "12345678-1234-1234-1234-123456789abc"
OP_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def test_adjust_payload_validates_boundaries():
    # Catch zero or over-cap adjustments and unsafe reasons before proposal.
    assert adjust.payload(CUSTOMER.upper(), "-5000", "error-fix", cap=5000) == {
        "customer": CUSTOMER, "points": -5000, "reason": "error-fix"
    }
    for points in ("0", "5001", "-5001", "1.0", " 1", "+0001"):
        assert adjust.payload(CUSTOMER, points, "error-fix", cap=5000) is None
    for reason in ("abcd", "a" * 201, "valid\nreason", "valid\x7freason", "ошибка заказа", "Error-Fix", None):
        assert adjust.payload(CUSTOMER, "1", reason, cap=5000) is None
    assert adjust.payload("not-a-uuid", "1", "error-fix", cap=5000) is None
    assert adjust.payload(CUSTOMER, "1", "error-fix", cap=0) is None


def test_proposal_arguments_require_exact_typed_shape():
    # Catch swapped, repeated or extra flags before accepting a proposal.
    words = ["--customer", CUSTOMER, "--points", "-548", "--reason", "error-fix"]
    assert adjust.proposal_args(words, cap=5000) == {
        "customer": CUSTOMER, "points": -548, "reason": "error-fix"
    }
    for bad in (words[:-1], words + ["--extra", "x"],
                ["--points", "-548", "--customer", CUSTOMER, "--reason", "error-fix"],
                ["--customer", CUSTOMER, "--points", "-5001", "--reason", "error-fix"]):
        assert adjust.proposal_args(bad, cap=5000) is None


def test_dispatcher_outcome_is_success_only_when_proven():
    # Catches a transport failure or unparseable answer being reported as money moved.
    ok = b'{"ok": true, "op": "adjust", "result": {"replayed": false}}'
    def run(**over):
        return adjust.outcome({"exit": 0, "stdout": ok, "timeout": False, "truncated": False} | over)
    assert run() == "ok"
    assert run(stdout=ok.replace(b"false}", b"true}")) == "replayed"
    for over in ({"exit": 255}, {"exit": None}, {"timeout": True}, {"truncated": True},
                 {"stdout": b"not json"}, {"stdout": b'{"ok": true, "op": "customer"}'}, {"exit": 1, "stdout": ok}):
        assert run(**over) == "unknown", over
    assert run(exit=1, stdout=b'{"ok": false, "error": {"code": "conflict"}}') == "conflict"
    assert run(exit=1, stdout=b'{"ok": false, "error": {"code": "refused"}}') == "refused"
    assert run(not_configured=True) == "not-configured"


def test_fingerprint_binds_every_execution_and_thread_field():
    # Catch a modified payload or destination before executing an approved op.
    data = {"op_id": OP_ID, "customer": CUSTOMER, "points": -548,
            "reason": "error-fix", "channel": "C123456", "thread_ts": "1234567890.123456"}
    original = adjust.fingerprint(**data)
    assert len(original) == 64
    for key, replacement in {"op_id": CUSTOMER, "customer": OP_ID, "points": 548,
                             "reason": "goodwill", "channel": "C999999",
                             "thread_ts": "1234567890.123457"}.items():
        assert adjust.fingerprint(**(data | {key: replacement})) != original
