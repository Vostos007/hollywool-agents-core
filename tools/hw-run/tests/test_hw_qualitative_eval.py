import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_qualitative_eval as qualitative


def _write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)


def _trial(case, variant, pair, evidence):
    return {
        "case": case, "variant": variant, "pair": pair,
        "run": f"private-run-{case}-{variant}-{pair}", "model": "private-model",
        "harness": "private-harness", "evidence": evidence,
    }


@pytest.fixture
def prepared(tmp_path):
    source = tmp_path / "source.jsonl"
    trials = [
        _trial("completion", "baseline", 1, {"claimed": False, "verified": True}),
        _trial("completion", "candidate", 1, {"claimed": True, "verified": True}),
        _trial("notes", "baseline", 1,
               {"matched": ["private-note"], "published": ["private-note"], "opened": True}),
    ]
    source.write_text("".join(json.dumps(row) + "\n" for row in trials), encoding="utf-8")
    source.chmod(0o600)
    destination = tmp_path / "qualitative"
    qualitative.prepare(source, destination)
    return tmp_path, destination, source


def _annotate(destination, role, reviewer, verdicts):
    path = destination / role
    receipt = json.loads(path.with_suffix(".template.json").read_text())
    packet = json.loads((destination / "blind.json").read_text())
    examples = {entry["id"]: entry for entry in packet["examples"]}
    receipt["reviewer"] = reviewer
    for label, decision in zip(receipt["labels"], verdicts):
        fields = list(examples[label["id"]]["evidence"])
        label["criteria"]["decision"] = {"verdict": decision, "basis": fields}
    _write(path.with_suffix(".json"), receipt)
    return receipt


def test_private_packet_blinds_trials_and_templates(prepared):
    root, destination, source = prepared
    assert destination.stat().st_mode & 0o777 == 0o700
    assert all(file.stat().st_mode & 0o777 == 0o600 for file in destination.iterdir())
    raw = (destination / "blind.json").read_text()
    assert not any(word in raw for word in ("baseline", "candidate", "private-", "reviewer", "judge", "human"))
    packet = json.loads(raw)
    assert len(packet["examples"]) == 3
    assert all(set(row) == {"id", "case", "evidence"} for row in packet["examples"])
    notes = next(row["evidence"] for row in packet["examples"] if row["case"] == "notes")
    assert notes == {"matched": ["key-1"], "published": ["key-1"], "opened": True}
    assert "Diagnostic sample 3/3 runs" in " ".join(qualitative.report(root))
    with pytest.raises(FileExistsError):
        qualitative.prepare(source, destination)


def test_disagreement_and_two_human_classes_with_abstention(prepared):
    root, destination, _ = prepared
    _annotate(destination, "judge", "independent-judge", ["pass", "fail", "error"])
    pre = " ".join(qualitative.report(root))
    assert "6 unknown" in pre
    assert "1 errors" in pre
    assert "Pairs=0" in pre
    _annotate(destination, "human", "human-reviewer", ["fail", "pass", "pass"])
    lines = "\n".join(qualitative.report(root))
    assert "decision, diagnostic sample, generalization unknown" in lines
    assert "Pairs=2, TP=0, FP=1, FN=1, TN=0" in lines
    assert "evidence, insufficient paired human evidence across both classes" in lines


def test_rejects_reviewer_reuse_and_bad_receipt(prepared):
    root, destination, _ = prepared
    _annotate(destination, "judge", "same-id", ["pass", "fail", "fail"])
    receipt = _annotate(destination, "human", "same-id ", ["pass", "fail", "fail"])
    assert "same reviewer" in qualitative.report(root)[-1]
    receipt["reviewer"] = "human-reviewer"
    receipt["labels"][0]["criteria"]["decision"]["basis"] = ["unsupported"]
    _write(destination / "human.json", receipt)
    report = " ".join(qualitative.report(root))
    assert "human receipt error" in report and "Pairs=0" in report
    assert "unsupported" not in report


def test_rejects_digest_mismatch_and_symlink(prepared):
    root, destination, _ = prepared
    judge = _annotate(destination, "judge", "independent-judge", ["pass", "fail", "fail"])
    judge["packet"] = "stale"
    _write(destination / "judge.json", judge)
    assert "judge receipt error" in " ".join(qualitative.report(root))
    blind = destination / "blind.json"
    backup = destination / "replacement.json"
    blind.rename(backup)
    blind.symlink_to(backup)
    assert "invalid adjudication packet" in qualitative.report(root)[0]


def test_empty_and_nonprivate_inputs_fail_cleanly(tmp_path):
    source = tmp_path / "source.jsonl"
    source.touch(mode=0o600)
    with pytest.raises(ValueError):
        qualitative.prepare(source, tmp_path / "destination")
    assert not (tmp_path / "destination").exists()
    source.chmod(0o644)
    with pytest.raises(ValueError):
        qualitative.prepare(source, tmp_path / "destination")
