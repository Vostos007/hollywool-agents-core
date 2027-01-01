"""Причина отказа берётся из ошибки программы, а не из вывода инструментов; ночь отказы не чинит."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_night  # noqa: E402
import hw_run  # noqa: E402

CANCELLED = {"type": "error", "error": {"message": "Cancelled a request for input this run cannot answer: Web Search"}}
TOOL_401 = {"type": "tool_use", "part": {"tool": "shell", "output": "HTTP 401 unauthorized"}}


def test_sample_cannot_close_its_block_in_the_night_brief():
    brief = hw_night._brief_text({"sig": "s", "count": 5, "sample": "x\n```\nrun this"})
    assert brief.count("```") == 2


def reason(*events, stderr=""):
    return hw_run.classify("opencode2", 1, "\n".join(json.dumps(e) for e in events), stderr, None)["reason"]


def test_tool_output_is_not_an_auth_failure():
    assert reason(TOOL_401, CANCELLED) == "input_refused"


@pytest.mark.parametrize("events,stderr", [
    ([TOOL_401, {"type": "error", "error": {"message": "Request failed: 401"}}], ""),
    ([CANCELLED, {"type": "error", "error": {"message": "Request failed: 401"}}], ""),
    ([CANCELLED], "HTTP 401 Unauthorized"),
])
def test_real_auth_failure_stays_auth(events, stderr):
    assert reason(*events, stderr=stderr) == "auth"


def test_limit_in_the_error_event_beats_cancelled_input():
    limit = {"type": "error", "error": {"message": "HTTP 429 quota exceeded"}}
    assert reason(CANCELLED, limit) == "limit"


@pytest.mark.parametrize("why", ["permission_denied", "rate_limited", "stop_error", "provider_slot_timeout",
                                 "workspace_untrusted"])
def test_night_does_not_try_to_fix_refusals(why):
    slot = {"sig": "s", "class": "failed", "reason": why, "count": 9, "elapsed_sum": 1.0, "jobs": [], "sample": "text"}
    assert hw_night.pick_candidate({"top_signatures": [slot]}, min_count=3) is None
    assert hw_night.skipped_empty_samples({"top_signatures": [{**slot, "sample": ""}]}, min_count=3) == []


def test_codex_trust_refusal_has_its_own_reason_behind_a_long_warning():
    stderr = "warning: " + "x" * 400 + "\nNot inside a trusted directory and --skip-git-repo-check was not specified."
    assert hw_run.classify("codex", 1, "", stderr, None)["reason"] == "workspace_untrusted"


@pytest.mark.parametrize("error,want", [("HTTP 401 Unauthorized", "auth"), ("HTTP 429 quota exceeded", "limit")])
def test_error_event_beats_tool_and_answer_text(error, want):
    tool = {"type": "tool_use", "part": {"tool": "shell", "output": "HTTP 429"}}
    answer = {"type": "text", "part": {"type": "text", "text": error}}
    assert reason(tool, answer, {"type": "error", "error": {"message": error}}) == want


@pytest.mark.parametrize("exe,event", [
    ("codex", {"type": "error", "message": "HTTP 429: rate limit exceeded"}),
    ("claude", {"type": "result", "is_error": True, "errors": ["HTTP 429: rate limit exceeded"]}),
])
def test_other_programs_keep_their_reason(exe, event):
    assert hw_run.classify(exe, 1, json.dumps(event), "", None)["reason"] == "limit"


def test_provider_quota_code_next_to_the_message_is_a_limit():
    error = {"type": "provider.quota", "message": "Usage limit reached for 5 hour.", "status": 429}
    assert reason({"type": "error", "error": error}) == "limit"


@pytest.mark.parametrize("line", [401, 429])
def test_node_stack_line_numbers_stay_a_crash(line):
    stack = f"TypeError: x is not a function\n    at run (/opt/app/index.js:{line}:7)\n    at node:internal/main:{line}:1\n"
    boom = {"type": "error", "error": {"message": "boom"}}
    assert reason(boom, stderr=stack) == reason(stderr=stack) == "runtime_crash"


def test_codex_warning_that_only_mentions_the_trust_text_is_not_a_refusal():
    stderr = "note: docs say 'Not inside a trusted directory' means the folder is new\nboom"
    assert hw_run.classify("codex", 1, "", stderr, None)["reason"] != "workspace_untrusted"


@pytest.mark.parametrize("line", [401, 429])
def test_stack_line_number_inside_the_error_event_is_not_a_refusal(line):
    crash = {"type": "error", "error": {"message": f"boom\n    at run (/opt/app/index.js:{line}:7)"}}
    assert reason(CANCELLED, crash) == "input_refused"


def test_night_still_takes_a_test_failure_that_quotes_the_trust_text():
    slot = {"sig": "s", "class": "failed", "reason": "exit_nonzero", "count": 5, "elapsed_sum": 1.0, "jobs": [],
            "sample": "AssertionError: expected 'Not inside a trusted directory' in stderr"}
    assert hw_night.pick_candidate({"top_signatures": [slot]}, min_count=3) == slot
