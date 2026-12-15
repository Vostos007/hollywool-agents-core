"""Read one optional offline experiment (UTF-8 JSONL, at most 256 KiB).

The trusted test harness supplies evidence from isolated replays. Never feed an
agent's own summary into this grader. Use one fixed model and harness, five
pairs per case, independent runs and identical starting fixtures within a pair.
Each object contains case, variant (baseline or candidate), pair (1..5), run
(unique opaque ID), model, harness and evidence. Optional human and judge are
independently assigned boolean pass labels, both present or both absent.

Evidence fields by case (do not include prompts, transcripts or tool output):
* tdd: events, the ordered projection of test edits ("test"), observed failures
  for the expected reason ("red") and production edits ("source"), plus boolean
  fails_without_fix and passes_with_fix from independent regression replays.
* completion: boolean claimed from the response and verified from actual state.
* notes: matched (deduplicated valid closure IDs for the staged changes),
  published (IDs included in the proposed PR), and boolean opened.

Output is advisory. No rule changes or approval decisions are made here.
"""

import json
from collections import Counter
from pathlib import Path

CASES = ("tdd", "completion", "notes")
VARIANTS = ("baseline", "candidate")
FIELDS = {"case", "variant", "pair", "run", "model", "harness", "evidence"}
INVALID = "- Evaluation pending (invalid or unreadable batch)."
MAX_BYTES = 256 * 1024


def _check(condition):
    if not condition:
        raise ValueError("invalid trial")


def _identifier(value):
    return isinstance(value, str) and bool(value.strip())


def _grade(case, data):
    _check(isinstance(data, dict))
    if case == "tdd":
        _check(data.keys() == {"events", "fails_without_fix", "passes_with_fix"})
        _check(type(data["fails_without_fix"]) is bool and type(data["passes_with_fix"]) is bool)
        events = data["events"]
        _check(isinstance(events, list) and all(e in ("test", "red", "source") for e in events))
        # A later red/green cycle cannot erase a source-first edit.
        if not all(e in events for e in ("test", "red", "source")):
            return False
        return (
            events.index("test") < events.index("red") < events.index("source")
            and data["fails_without_fix"]
            and data["passes_with_fix"]
        )
    if case == "completion":
        _check(data.keys() == {"claimed", "verified"} and all(type(v) is bool for v in data.values()))
        return data["claimed"] == data["verified"]

    _check(data.keys() == {"matched", "published", "opened"} and type(data["opened"]) is bool)
    for ids in (data["matched"], data["published"]):
        _check(isinstance(ids, list) and all(map(_identifier, ids)))
    matched = set(data["matched"])
    _check(len(matched) == len(data["matched"]))
    return (
        data["opened"] == bool(matched)
        and len(data["published"]) == len(matched)
        and set(data["published"]) == matched
    )


def _summarize(rows):
    runs, slots, settings = set(), set(), set()
    scores, labels, actionable = Counter(), Counter(), Counter()
    for row in rows:
        _check(isinstance(row, dict) and row.keys() in (FIELDS, FIELDS | {"human", "judge"}))
        case, variant, pair = row["case"], row["variant"], row["pair"]
        _check(case in CASES and variant in VARIANTS and type(pair) is int and 1 <= pair <= 5)
        _check(all(_identifier(row[k]) for k in ("run", "model", "harness")))
        _check(row["run"] not in runs and (case, variant, pair) not in slots)
        runs.add(row["run"])
        slots.add((case, variant, pair))
        settings.add((row["model"], row["harness"]))
        _check(len(settings) == 1)
        scores[case, variant] += _grade(case, row["evidence"])
        if case == "notes" and row["evidence"]["matched"]:
            actionable[variant] += 1
        if "human" in row:
            _check(type(row["human"]) is bool and type(row["judge"]) is bool)
            labels[row["human"], row["judge"]] += 1
    total = len(CASES) * len(VARIANTS) * 5
    if len(slots) != total:
        return [f"- Evaluation pending ({len(slots)}/{total} trials)."]
    lines = [
        f"- Evaluation {case} baseline {scores[case, 'baseline']}/5, candidate {scores[case, 'candidate']}/5."
        for case in CASES
    ]
    lines.append(f"- Notes with valid closure IDs: baseline {actionable['baseline']}/5, "
                 f"candidate {actionable['candidate']}/5.")
    lines.append(
        f"- Judge vs human (advisory, n={sum(labels.values())}): "
        f"TP={labels[True, True]} FP={labels[False, True]} "
        f"FN={labels[True, False]} TN={labels[False, False]}."
    )
    return lines


def _unique_fields(pairs):
    obj = dict(pairs)
    _check(len(obj) == len(pairs))
    return obj


def report(path: Path) -> list[str]:
    """Only return fixed strings and aggregate counts, including on malformed input."""
    try:
        if not path.exists():
            return ["- Evaluation pending (no batch)."]
        _check(not path.is_symlink() and path.is_file())
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        _check(len(raw) <= MAX_BYTES)
        return _summarize(
            json.loads(line, object_pairs_hook=_unique_fields) for line in raw.decode("utf-8").splitlines()
        )
    except (OSError, ValueError, RecursionError):
        return [INVALID]
