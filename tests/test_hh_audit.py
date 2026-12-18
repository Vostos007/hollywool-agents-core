"""Audit JSONL: event ids, decisions, turn results - never tokens, never ignored bodies."""
import json
import logging

import pytest

from tools.hh import audit, safelog

FAKE_BOT = "xo" "xb-test-FAKE"
FAKE_APP = "xa" "pp-test-FAKE"


def test_audit_writes_one_json_line_per_record(tmp_path):
    # Given the audit writer with fixed date and stamp
    writer = audit.Audit(tmp_path, today=lambda: "2026-11-02", stamp=lambda: "2026-11-02T21:00:00+03:00")
    # When decisions are recorded
    writer.record("routed", event_id="E1", profile="general", authority="report", turn_rc=None, posts=[])
    writer.record("turn_done", event_id="E1", turn_rc=0)
    # Then each is one JSON object on its own line in the dated file
    lines = (tmp_path / "audit-2026-11-02.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["kind"] for line in lines] == ["routed", "turn_done"]
    assert json.loads(lines[0])["event_id"] == "E1"


def test_audit_refuses_secret_like_values(tmp_path):
    # Given a record that would carry something shaped like a token
    writer = audit.Audit(tmp_path, today=lambda: "2026-11-02", stamp=lambda: "s")
    # When it is recorded
    # Then the writer refuses and writes nothing
    with pytest.raises(audit.AuditRefused):
        writer.record("routed", detail=FAKE_BOT)
    # The writer wrote nothing; the conftest's own isolation dirs may exist.
    assert list(tmp_path.glob("audit-*")) == []


def test_audit_refuses_nested_app_token_without_writing(tmp_path):
    writer = audit.Audit(tmp_path, today=lambda: "2026-11-02", stamp=lambda: "s")
    with pytest.raises(audit.AuditRefused):
        writer.record("routed", detail={"nested": [FAKE_APP]})
    assert list(tmp_path.glob("audit-*")) == []


def test_safelog_prints_only_the_exception_type(caplog):
    # Given an exception whose text contains the real token (today's leak shape)
    try:
        raise ValueError(f"broken header: xo" "xb-real {FAKE_BOT}")
    except ValueError as exc:
        with caplog.at_level(logging.ERROR):
            safelog.log_exc(logging.getLogger("hh"), "slack post", exc)
    # Then the log carries the action and the type, never the message or a traceback
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "ValueError" in joined
    assert FAKE_BOT not in joined
    assert "broken header" not in joined
    assert "Traceback" not in caplog.text
