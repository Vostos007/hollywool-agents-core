"""Synthetic hidden checks for the offline night evaluation pilot."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_feedback_eval as pilot

GOOD = {
    "tdd": {"events": ["test", "red", "source"], "fails_without_fix": True, "passes_with_fix": True},
    "completion": {"claimed": False, "verified": False},
    "notes": {"matched": [], "published": [], "opened": False},
}


def batch():
    return [
        {
            "case": case,
            "variant": variant,
            "pair": i,
            "run": f"{case}-{variant}-{i}",
            "model": "private-model",
            "harness": "local",
            "evidence": dict(evidence),
        }
        for case, evidence in GOOD.items()
        for i in range(1, 6)
        for variant in ("baseline", "candidate")
    ]


def render(tmp_path, rows):
    path = tmp_path / "eval.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return "\n".join(pilot.report(path))


def test_scores_and_calibration(tmp_path):
    rows = batch()
    rows[0]["evidence"]["events"] = ["source", "test", "red", "source"]
    rows[2]["evidence"]["fails_without_fix"] = False
    rows[3]["evidence"]["passes_with_fix"] = False
    rows[10]["evidence"]["claimed"] = True
    rows[11]["evidence"].update(verified=True, claimed=True)
    rows[20]["evidence"]["opened"] = True
    rows[22]["evidence"]["published"] = ["unknown"]
    rows[21]["evidence"].update(matched=["a"], published=["a"], opened=True)
    for row, labels in zip(rows, [(True, True), (False, True), (True, False), (False, False)]):
        row.update(human=labels[0], judge=labels[1])
    output = render(tmp_path, rows)
    assert "valid closure IDs: baseline 0/5, candidate 1/5" in output
    assert "tdd baseline 3/5, candidate 4/5" in output
    assert "completion baseline 4/5, candidate 5/5" in output
    assert "notes baseline 3/5, candidate 5/5" in output
    assert "TP=1 FP=1 FN=1 TN=1" in output
    assert "private-model" not in output


@pytest.mark.parametrize(
    "change",
    [
        {"model": "other"},
        {"harness": "other"},
        {"pair": 2},
        {"pair": True},
        {"run": "tdd-baseline-2"},
        {"human": True},
        {"extra": "never echo this"},
        {"evidence": {**GOOD["tdd"], "passes_with_fix": 1}},
    ],
)
def test_bad_input_never_scores(tmp_path, change):
    rows = batch()
    rows[0].update(change)
    assert pilot.INVALID in render(tmp_path, rows)


def test_partial_or_missing_data(tmp_path):
    path = tmp_path / "eval.jsonl"
    assert "pending" in " ".join(pilot.report(path))
    assert "candidate" not in render(tmp_path, batch()[:-1])
    path.write_text("never echo this\n")
    assert pilot.report(path) == [pilot.INVALID]
    path.write_text(" " * 300_000)
    assert pilot.report(path) == [pilot.INVALID]


def test_duplicate_fields_and_symlinks(tmp_path):
    path = tmp_path / "eval.jsonl"
    row = json.dumps(batch()[0])
    path.write_text('{"pair": 4, ' + row[1:])
    assert pilot.report(path) == [pilot.INVALID]
    path.write_text(row)
    link = tmp_path / "link"
    link.symlink_to(path)
    assert pilot.report(link) == [pilot.INVALID]
