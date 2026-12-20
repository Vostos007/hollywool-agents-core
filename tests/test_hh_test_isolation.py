"""The isolation guard itself (#984): an Inbox wired the way the listener
wires it (default state dir from HOME, subprocess `gh` from PATH) must not
reach the real gh — the conftest fake answers, exits 99, and the record
stays pending in the fallback file."""
import json
import os
from pathlib import Path

from tools.hh import inbox, sayd


def test_given_default_gh_wiring_when_inbox_delivers_then_real_gh_is_unreachable():
    box = inbox.Inbox(gh=sayd.GhRunner())
    assert box.path == Path(os.environ["HOME"]) / ".local/state/hh/coordinator-inbox.jsonl"
    marker = Path(os.environ["GH_GUARD_MARKER"])
    assert box.submit(inbox.content_key("isolation", "probe"), "H_H: guard", ["probe"]) is True
    assert marker.exists()  # the gh call ran the conftest fake, never the real binary
    assert "api repos/" in marker.read_text(encoding="utf-8")
    pending = [json.loads(line) for line in box.path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(pending) == 1  # the failed delivery stays pending, nothing dropped
