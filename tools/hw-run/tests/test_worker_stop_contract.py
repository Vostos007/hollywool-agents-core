"""Offline transcript and timeout handling for the worker stop hook."""

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "wrap"))
import hw_run_stop as stop


@pytest.mark.parametrize("argument, expected", [
    ("--timeout 21 -- example", 21),
    ("-- example --timeout 21", None),
    ("--timeout=12 --timeout 5 -- example", 5),
])
def test_timeout_belongs_to_start_arguments(argument, expected):
    assert stop._start_timeout("hw_run_view.py start task " + argument) == expected


def test_rejected_receipt_does_not_block():
    assert stop.find_own_job("broken") == (None, None, None)
    assert stop.decide({}) is None


@pytest.mark.parametrize("state,block", [("running", True), ("done", False)])
def test_stop_only_blocks_own_live_job(tmp_path, monkeypatch, state, block):
    job = "job-" + "0" * 8 + "T000000-abcdef"
    transcript = tmp_path / "synthetic.jsonl"
    use = {"type": "tool_use", "id": "test", "input": {"command": "hw_run_view.py start task -- x"}}
    result = {"type": "tool_result", "tool_use_id": "test", "content": json.dumps({"job_id": job})}
    transcript.write_text("\n".join(json.dumps({"type": role, "message": {"content": [item]}})
                                    for role, item in [("assistant", use), ("user", result)]))

    def status(args, **kwargs):
        assert args == ["status", job]
        return {"state": state, "started_at": 50}, 0

    monkeypatch.setattr(stop.view, "run_hw", status)
    decision = stop.decide({"agent_type": "hw-run-job", "agent_transcript_path": str(transcript)}, now=55)
    if block:
        assert decision["decision"] == "block"
        assert job in decision["reason"]
    else:
        assert decision is None
