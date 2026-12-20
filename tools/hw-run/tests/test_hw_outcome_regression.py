"""Measured regression replays and draft-only publication."""

import json
import runpy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_outcome_regression as regression

A, B, C, D = (letter * 40 for letter in "abcd")
ITEM = {
    "id": "release-1",
    "project": "demo",
    "metric": "time",
    "sha": B,
    "direction": "lower",
    "threshold": 2,
}
ROWS = [
    {
        "id": stage,
        "target": "release-1",
        "stage": stage,
        "sha": sha,
        "value": value,
        "at": f"2026-03-0{i}T12:00:00Z",
        "confirmed": True,
    }
    for i, (stage, sha, value) in enumerate(
        [("before", A, 2), ("after", B, 3), ("fix", C, 1)], 1
    )
]


@pytest.mark.parametrize(
    "direction,values", [("lower", (2, 3, 1)), ("higher", (2, 1, 3))]
)
def test_failure_replays_until_a_confirmed_fix(tmp_path, direction, values):
    item = dict(ITEM, direction=direction, metric="private\nprint('unexpected')")
    rows = [dict(r, value=v) for r, v in zip(ROWS, values)]
    red = regression.generate(item, rows[:2], tmp_path)
    assert "private" not in red.read_text() + red.with_suffix(".json").read_text()
    with pytest.raises(AssertionError):
        runpy.run_path(str(red))["test_observed_outcome"]()
    green = regression.generate(item, rows[::-1], tmp_path)
    replay = runpy.run_path(str(green))
    replay["test_observed_outcome"]()
    with pytest.raises(AssertionError):
        replay["check_value"](values[1])
    assert green == regression.generate(item, rows, tmp_path)
    green.write_text("someone else's work")
    with pytest.raises(FileExistsError):
        regression.generate(item, rows, tmp_path)


@pytest.mark.parametrize(
    "delta",
    [
        {"confirmed": 1},
        {"target": "another"},
        {"sha": C},
        {"at": ROWS[0]["at"]},
        {"value": True},
        {"value": 2},
        {"value": float("nan")},
        {"value": float("inf")},
    ],
)
def test_unconfirmed_or_unmatched_failures_cannot_be_used(tmp_path, delta):
    with pytest.raises(ValueError):
        regression.generate(ITEM, [ROWS[0], dict(ROWS[1], **delta)], tmp_path)
    assert not list(tmp_path.iterdir())


def test_no_cherry_picking_after_later_recovery(tmp_path):
    newer = dict(ROWS[1], id="later", at="2026-03-02T18:00:00Z", value=1)
    with pytest.raises(ValueError):
        regression.generate(ITEM, ROWS + [newer], tmp_path)


def test_publish_is_explicit_and_exact(tmp_path, monkeypatch):
    folder = tmp_path / "tests" / "outcomes"
    test = regression.generate(ITEM, ROWS, folder)
    (tmp_path / ".git").write_text("gitdir: example")
    repo = "owner/demo"
    branch = regression.branch_for(test)
    calls = []
    pr = {"headRefOid": D, "url": "https://github.com/owner/demo/pull/42"}

    def fake(root, *args):
        calls.append(args)
        if args[:2] == ("git", "ls-remote"):
            return C + "\trefs/heads/main" if args[-1] == "refs/heads/main" else ""
        if args[:2] == ("git", "ls-tree"):
            return "100644 blob example"
        if args[:2] == ("git", "remote"):
            return "https://github.com/owner/demo.git"
        if args[:2] == ("git", "diff"):
            return "\n".join("A\t" + str(p.relative_to(root)) for p in folder.iterdir())
        if args[:2] == ("git", "show"):
            return (root / args[-1].split(":")[1]).read_text()
        if args[:3] == ("gh", "pr", "list"):
            return json.dumps([pr] if ("git", "push") in [a[:2] for a in calls] else [])
        return {
            ("git", "rev-parse"): str(root),
            ("git", "rev-list"): D + " " + C,
            ("git", "branch"): branch,
            ("gh", "pr"): pr["url"],
        }.get(args[:2], "")

    monkeypatch.setattr(regression, "_run", fake)
    for expected in [A, D, D]:
        if expected == A:
            with pytest.raises(ValueError):
                regression.publish(ITEM, ROWS, tmp_path, repo, expected)
            assert all(a[:2] != ("git", "push") for a in calls)
        else:
            assert regression.publish(ITEM, ROWS, tmp_path, repo, expected) == pr["url"]
    assert sum(a[:2] == ("git", "push") for a in calls) == 1
    assert sum(a[:3] == ("gh", "pr", "create") and "--draft" in a for a in calls) == 1
    with pytest.raises(ValueError):
        regression.publish(ITEM, ROWS, tmp_path, "wrong/demo", D)
    with pytest.raises(ValueError):
        regression.publish(ITEM, ROWS[:2], tmp_path, repo, D)


def test_guard_breach_alone_blocks_success(tmp_path):
    item = dict(ITEM, ceiling=100)
    guarded = [dict(r, value=1, guard=g) for r, g in zip(ROWS, (90, 110, 95))]
    test = regression.generate(item, guarded, tmp_path)
    replay = runpy.run_path(str(test))
    replay["test_observed_outcome"]()
    with pytest.raises(AssertionError):
        replay["check_value"](1, 120)
    with pytest.raises(ValueError):
        regression.generate(item, guarded[:2] + [dict(guarded[2], guard=110)], tmp_path)
