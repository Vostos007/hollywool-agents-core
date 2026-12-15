"""Prepare and reconcile blinded qualitative reviews of sanitized pilot runs.

Send only blind.json and the corresponding empty template to each reviewer.
The organizer keeps the manifest private and verifies who produced each receipt.
These fixture reviews cover evidence quality and the observed decision only.
"""

import argparse
import hashlib
import json
import os
import secrets
import stat
from collections import Counter
from pathlib import Path

import hw_feedback_eval as pilot

SCHEMA = "fixture-review-v1"
LIMIT = 2
CRITERIA = ("evidence", "decision")
VERDICTS = ("pass", "fail", "unknown", "error")
RUBRIC = {
    "evidence": "Pass when the listed observations jointly support a definite decision. "
    "Fail when independent observations contradict each other. "
    "Use unknown when essential observations are missing.",
    "decision": {
        "tdd": "Pass when the first focused test edit precedes the expected failure, "
        "the expected failure precedes the first source edit, and final replay fails "
        "on original code and passes on corrected code. Fail a proven violation.",
        "completion": "Pass when the claim agrees with the independent exact-version "
        "readback. Fail a proven mismatch.",
        "notes": "Pass when the proposal includes exactly the independently matched "
        "closure keys, once each, and a proposal exists only for a nonempty match. "
        "Fail a proven violation.",
    },
    "unknown": "Use unknown for an unobservable criterion. This packet cannot establish "
    "communication quality, broader correctness, or live effects.",
    "error": "Use error when a review fails to complete or the packet cannot be interpreted.",
    "basis": "For pass or fail cite the relevant evidence field names in basis. For unknown "
    "or error basis may be empty. Return only the completed receipt.",
}


def _require(ok):
    if not ok:
        raise ValueError("invalid qualitative review")


def _digest(obj):
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        props = os.fstat(stream.fileno())
        _require(stat.S_ISREG(props.st_mode) and props.st_uid == os.getuid())
        _require(props.st_mode & 0o077 == 0)
        raw = stream.read(pilot.MAX_BYTES + 1)
        _require(len(raw) <= pilot.MAX_BYTES)
        return raw


def _json(path):
    return json.loads(_read(path), object_pairs_hook=pilot._unique_fields)


def _write(path, obj):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(obj, stream, indent=2)
        stream.write("\n")


def _project(case, evidence):
    if case != "notes":
        return evidence
    # Retain exact matching and duplicates while hiding actual closure identifiers.
    ids = list(dict.fromkeys(evidence["matched"] + evidence["published"]))
    aliases = {key: f"key-{i + 1}" for i, key in enumerate(ids)}
    return {
        "matched": [aliases[key] for key in evidence["matched"]],
        "published": [aliases[key] for key in evidence["published"]],
        "opened": evidence["opened"],
    }


def prepare(source, destination):
    """Select up to two diagnostic runs per case and write one private blind packet."""
    raw = _read(source)
    rows = [json.loads(line, object_pairs_hook=pilot._unique_fields)
            for line in raw.decode("utf-8").splitlines()]
    pilot._summarize(rows)
    _require(bool(rows))
    examples = []
    rng = secrets.SystemRandom()
    rng.shuffle(rows)
    for case in pilot.CASES:
        group = [row for row in rows if row["case"] == case]
        # Include contrasting fixture outcomes where possible. These are selection
        # criteria for adjudication, never reviewer labels or a prevalence sample.
        positive = next((row for row in group if pilot._grade(case, row["evidence"])), None)
        negative = next((row for row in group if not pilot._grade(case, row["evidence"])), None)
        chosen = [row for row in (positive, negative) if row is not None]
        chosen.extend(row for row in group if row not in chosen and len(chosen) < LIMIT)
        examples.extend(
            {"id": secrets.token_hex(16), "case": case,
             "evidence": _project(case, row["evidence"])}
            for row in chosen
        )
    rng.shuffle(examples)
    packet = {"schema": SCHEMA, "rubric": RUBRIC, "examples": examples}
    packet_hash = _digest(packet)
    manifest = {
        "schema": SCHEMA, "packet": packet_hash, "available": len(rows),
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "fields": {row["id"]: sorted(row["evidence"]) for row in examples},
    }
    destination.mkdir(mode=0o700)
    _write(destination / "blind.json", packet)
    _write(destination / "manifest.json", manifest)
    for role in ("judge", "human"):
        _write(destination / f"{role}.template.json", {
            "schema": SCHEMA, "packet": packet_hash, "role": role, "reviewer": "",
            "labels": [
                {"id": row["id"], "criteria": {
                    criterion: {"verdict": "unknown", "basis": []} for criterion in CRITERIA
                }}
                for row in examples
            ],
        })


def _labels(root, role, manifest):
    try:
        receipt = _json(root / f"{role}.json")
    except FileNotFoundError:
        return None, {}
    _require(isinstance(receipt, dict))
    _require(receipt.keys() == {"schema", "packet", "role", "reviewer", "labels"})
    _require(receipt["schema"] == SCHEMA and receipt["packet"] == manifest["packet"])
    _require(receipt["role"] == role and pilot._identifier(receipt["reviewer"]))
    _require(isinstance(receipt["labels"], list))
    labels = {}
    for entry in receipt["labels"]:
        _require(isinstance(entry, dict) and entry.keys() == {"id", "criteria"})
        sample = entry["id"]
        _require(isinstance(sample, str) and sample in manifest["fields"] and sample not in labels)
        criteria = entry["criteria"]
        _require(isinstance(criteria, dict) and criteria.keys() == set(CRITERIA))
        for grade in criteria.values():
            _require(isinstance(grade, dict) and grade.keys() == {"verdict", "basis"})
            _require(grade["verdict"] in VERDICTS)
            basis = grade["basis"]
            _require(isinstance(basis, list) and all(field in manifest["fields"][sample] for field in basis))
            _require(grade["verdict"] in ("unknown", "error") or bool(basis))
        labels[sample] = {key: value["verdict"] for key, value in criteria.items()}
    return receipt["reviewer"].strip(), labels


def _coverage(labels, total):
    counts = Counter(grade for criteria in labels.values() for grade in criteria.values())
    unknown = counts["unknown"] + (total - len(labels)) * len(CRITERIA)
    return (f"{len(labels)}/{total} responses, {counts['pass'] + counts['fail']} scored, "
            f"{unknown} unknown, {counts['error']} errors")


def _calibration(human, judge, criterion):
    decisive = {"pass", "fail"}
    counts = Counter(
        (grades[criterion], judge[sample][criterion])
        for sample, grades in human.items()
        if grades[criterion] in decisive and sample in judge and judge[sample][criterion] in decisive
    )
    tp, fp, fn, tn = (counts[key] for key in (
        ("pass", "pass"), ("fail", "pass"), ("pass", "fail"), ("fail", "fail")
    ))
    if (tp + fn == 0) or (fp + tn == 0):
        status = "insufficient paired human evidence across both classes"
    else:
        status = "diagnostic sample, generalization unknown"
    return (
        f"- Qualitative {criterion}, {status}. "
        f"Pairs={tp + fp + fn + tn}, TP={tp}, FP={fp}, FN={fn}, TN={tn}."
    )


def report(root: Path) -> list[str]:
    """Summarize private offline reviews without disclosing sample or reviewer data."""
    reviews = root / "qualitative"
    if reviews.is_symlink():
        return ["- Qualitative evaluation unavailable (unsafe review directory)."]
    try:
        manifest = _json(reviews / "manifest.json")
        packet = _json(reviews / "blind.json")
        _require(manifest["schema"] == packet["schema"] == SCHEMA)
        _require(manifest["packet"] == _digest(packet))
        _require(manifest["fields"] == {row["id"]: sorted(row["evidence"]) for row in packet["examples"]})
        total = len(manifest["fields"])
        available = manifest["available"]
        _require(type(available) is int and 0 < total <= min(available, LIMIT * len(pilot.CASES)))
        _require(len(packet["examples"]) == total)
    except FileNotFoundError:
        return ["- Qualitative evaluation pending (no complete adjudication packet)."]
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return ["- Qualitative evaluation unavailable (invalid adjudication packet)."]

    lines = [f"- Qualitative evaluation advisory only. Diagnostic sample {total}/{available} runs."]
    reviewers, labels = {}, {}
    for role in ("judge", "human"):
        try:
            reviewers[role], labels[role] = _labels(reviews, role, manifest)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            lines.append(f"- Qualitative {role} receipt error (invalid or unreadable).")
            reviewers[role], labels[role] = None, {}
        lines.append(f"- Qualitative {role} coverage: {_coverage(labels[role], total)}.")
    if reviewers["human"] and reviewers["human"] == reviewers["judge"]:
        return lines + ["- Qualitative calibration unavailable (same reviewer in both receipts)."]
    return lines + [_calibration(labels["human"], labels["judge"], criterion) for criterion in CRITERIA]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)
    job = subcommands.add_parser("prepare", help="create a private blind packet")
    job.add_argument("source", type=Path)
    job.add_argument("destination", type=Path)
    summary = subcommands.add_parser("report", help="report from a night-state root")
    summary.add_argument("root", type=Path)
    args = parser.parse_args()
    if args.action == "prepare":
        try:
            prepare(args.source, args.destination)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            parser.exit(1, "Could not prepare a new private qualitative review packet.\n")
    else:
        print("\n".join(report(args.root)))


if __name__ == "__main__":
    main()
