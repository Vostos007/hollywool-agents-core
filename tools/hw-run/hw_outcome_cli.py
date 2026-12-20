"""Owner feedback intake. Never read arbitrary transcripts or publish from a report."""

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import hw_outcome_board as board
import hw_outcomes as ledger
from hw_outcome_digest import REASONS, digest


def snapshot(root, rows, key):
    ledger.require(ledger.SLUG.fullmatch(key))
    ledger.private(root, True)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        ledger.require(rows == ledger.read(root))
        return _freeze(root, rows, key)
    finally:
        os.close(fd)


def _freeze(root, rows, key):
    folder = root / "boards" / key
    selected = []
    for item in report(root)["items"]:
        if item["status"] in ("observing", "due", "recheck"):
            item["risk"] |= item["status"] == "recheck"
            selected.append(item)
    chosen = {card["id"] for card in board.sample(selected)}
    items = [r for r in rows if r["kind"] == "release" and r["id"] in chosen]
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    ledger.private(folder.parent, True)
    final = folder
    if final.exists() or final.is_symlink():
        raise FileExistsError
    folder = root / (".pending-" + uuid4().hex)
    folder.mkdir(mode=0o700, exist_ok=False)

    frozen = {
        "created": ledger.now().isoformat().replace("+00:00", "Z"),
        "items": items,
        "offset": len(rows),
        "order": [r["id"] for r in board.sample(items)],
    }
    binding = hashlib.sha256(json.dumps(frozen, sort_keys=True).encode()).hexdigest()
    # Keep immutable release records unchanged. Only the displayed cards
    # carry the follow-up context, never the text or origin of a report.
    reviewing = {i["id"] for i in selected if i["status"] == "recheck"}
    by_id = {r["id"]: r for r in rows}
    reasons = {}
    for row in rows:
        if row.get("target") in reviewing and row["kind"] in ("signal", "link"):
            issue = row if row["kind"] == "signal" else by_id[row["signal"]]
            reasons.setdefault(row["target"], set()).add(REASONS[issue["reason"]])
    display = []
    for item in items:
        if item["id"] in reviewing:
            detail = ", ".join(sorted(reasons.get(item["id"], ())))
            note = "Проверяем повторно" + (f" · {detail}" if detail else "")
            item = dict(item, title=f"{note} — {item['title']}")
        display.append(item)
    revision = board.build(display, folder / "board.html", binding=binding)
    frozen["revision"] = revision
    with os.fdopen(
        os.open(folder / "packet.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
        "w",
    ) as f:
        json.dump(frozen, f)
    folder.rename(final)
    return {"directory": str(final), "revision": revision, "cards": len(items)}


def receipts(root, rows, errors=None):
    """Project receiver receipts at read time. SQLite has order within a board but no answer times."""
    boards = root / "boards"
    if not boards.exists():
        return []
    ledger.private(boards, True)
    answers = []
    releases = {r["id"]: r for r in rows if r["kind"] == "release"}
    for folder in sorted(boards.iterdir()):
        try:
            answers.extend(_packet(folder, rows, releases))
        except (
            ValueError,
            KeyError,
            TypeError,
            OSError,
            sqlite3.Error,
            RecursionError,
            AttributeError,
        ):
            if errors is None:
                raise
            errors.append("unavailable")
    return answers


def _packet(folder, rows, releases):
    answers = []
    ledger.private(folder, True)
    db = folder / "receiver" / "decisions.db"
    if not db.exists():
        return []
    ledger.private(db.parent, True)
    ledger.private(db)
    packet = folder / "packet.json"
    ledger.private(packet)
    frozen = json.loads(packet.read_bytes())
    page = folder / "board.html"
    ledger.private(page)
    ledger.require(hashlib.sha256(page.read_bytes()).hexdigest() == frozen["revision"])
    revision = frozen.pop("revision")
    binding = hashlib.sha256(json.dumps(frozen, sort_keys=True).encode()).hexdigest()
    ledger.require(f'data-evidence="{binding}"'.encode() in page.read_bytes())
    frozen["revision"] = revision
    items = frozen["items"]
    order = frozen["order"]
    ledger.require(order == sorted({r["id"] for r in items}) and 0 < len(order) <= 5)
    ledger.require(type(frozen["offset"]) is int and 0 < frozen["offset"] <= len(rows))
    for item in items:
        ledger.require(releases[item["id"]] == item)
    with closing(
        sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as conn:
        for uid, revision, choices in conn.execute(
            "SELECT id, revision, answers FROM answers ORDER BY rowid"
        ):
            ledger.require(revision == frozen["revision"])
            payload = json.dumps(
                {"id": uid, "revision": revision, "answers": json.loads(choices)}
            )
            for vote in board.decode(order, revision, payload):
                answers.append(
                    dict(
                        vote,
                        packet=folder.name,
                        offset=frozen["offset"],
                        created=frozen["created"],
                    )
                )
    return answers


def report(root, scores=()):
    return _report(root, ledger.read(root), scores)


def _report(root, rows, scores):
    result = ledger.summary(rows, scores)
    errors = []
    answers = receipts(root, rows, errors)
    # A later report may invalidate an earlier acceptance. No receiver timestamp
    # means separate boards cannot be ordered by name, file time or import time.
    pairs = []
    for item in result:
        target = item["id"]
        votes = {}
        for answer in answers:
            if answer["target"] == target and answer["verdict"] != "unknown":
                votes[answer["packet"]] = answer
        item["board_votes"] = {k: v["verdict"] for k, v in votes.items()}
        if votes:
            offset = max(v["offset"] for v in votes.values())
            current = [
                v
                for v in votes.values()
                if v["offset"] == offset and v["verdict"] != "unknown"
            ]
            verdicts = {v["verdict"] for v in current}
            issued = max(ledger.timestamp(v["created"]) for v in current)
            if errors or item["missed"]:
                item["status"] = "recheck"
                continue
            # Newer evidence takes precedence over a stale snapshot. A later
            # chat decision or a new board based on it can settle a dispute.
            if any(
                r.get("target") == target
                and (
                    r["kind"] in ("signal", "link")
                    or (
                        r["kind"] == "decision"
                        and r["verdict"] != "unknown"
                        and ledger.timestamp(r["at"]) >= issued
                    )
                )
                for r in rows[offset:]
            ):
                continue
            if len(verdicts) > 1:
                item["status"] = "recheck"
                continue
            verdict = verdicts.pop()
            item["status"] = verdict
            predictions = [
                r
                for r in rows[:offset]
                if r["kind"] == "prediction" and r["target"] == target
            ]
            if (
                predictions
                and not errors
                and {predictions[0]["verdict"], verdict} <= {"accept", "return"}
            ):
                pairs.append((predictions[0]["verdict"], verdict))
    linked = {r["signal"] for r in rows if r["kind"] == "link"}
    pending = []
    for r in rows:
        if r["kind"] == "unassigned" and r["id"] not in linked:
            candidates = [
                i["id"]
                for i in result
                if i["project"] == r["project"]
                and ledger.timestamp(i["at"]) <= ledger.timestamp(r["at"])
            ]
            pending.append(dict(r, candidates=candidates))
    known, outstanding = ledger.job_evidence(scores)
    unmatched = outstanding.difference(known)
    return {
        "unmatched_returns": len(unmatched),
        "job_scope": "available records only",
        "unavailable_boards": len(errors),
        "unassigned": pending,
        "items": result,
        "calibration": {
            "pairs": len(pairs),
            "agree": sum(a == b for a, b in pairs),
            "both_classes": len({b for a, b in pairs}) == 2,
            "advisory": True,
        },
    }


def _refresh_index(root, repo):
    try:
        import hw_project_index

        return hw_project_index.refresh(root, repo)
    except (ImportError, OSError, ValueError, TypeError, KeyError, RecursionError, AttributeError):
        return ["- Private project index unavailable."]


def _capture_replays(root, rows):
    try:
        import hw_outcome_regression

        return hw_outcome_regression.capture(root, rows)
    except (ImportError, OSError, ValueError, TypeError, KeyError, RecursionError, AttributeError):
        return ["- Private numeric replays unavailable."]


def nightly(root, scores, *, repo=None):
    if not root.exists():
        return []
    try:
        rows = ledger.read(root)
        data = _report(root, rows, scores)
        items = data["items"]
        attention = [
            r["id"]
            for r in items
            if r["status"] in ("recheck", "due", "partial", "return")
            or r["effect_due"]
            or r["job_returns"]
            or r["guard_active"]
        ]
        return [
            f"- Product outcomes: {len(items)} releases, {len(attention)} need follow-up, "
            f"{data['unavailable_boards']} unavailable boards, {len(data['unassigned'])} unassigned signals, {data['calibration']['pairs']} blind pairs. "
            + ", ".join(attention[:10]),
            f"Job history is bounded. Unmatched returns: {data['unmatched_returns']}.",
            *_capture_replays(root, rows),
            *_refresh_index(root, repo),
            *digest(data, limit=3),
        ]
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        AttributeError,
    ):
        return [
            "- Product evidence unavailable. Check private outcome history and board receipts."
        ]


def chat(project, target, reference, at, message):
    """Only explicit standalone words in the current owner turn, with a specific release."""
    verdict = {
        "принимаю": "accept",
        "частично": "partial",
        "переделай": "return",
        "доработать": "return",
        "пока не знаю": "unknown",
    }.get(message.strip().casefold().rstrip(".!"))
    ledger.require(verdict and reference.strip() and ledger.SLUG.fullmatch(target))
    digest = hashlib.sha256(
        json.dumps([project, target, reference]).encode()
    ).hexdigest()
    return {
        "kind": "decision",
        "id": "chat-" + digest,
        "project": project,
        "target": target,
        "at": at,
        "source": "chat",
        "verdict": verdict,
    }


def main(argv, root):
    parser = argparse.ArgumentParser(prog="hw-run outcomes", description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    modes.add_parser(
        "record",
        help="One sanitized release, signal, prediction or measurement on stdin",
    )
    prompt = modes.add_parser(
        "chat", help="Explicit owner response on stdin for a verified turn"
    )
    for arg in ("project", "target", "reference", "at"):
        prompt.add_argument(arg)
    modes.add_parser("report")
    modes.add_parser("brief").add_argument("words", nargs="*")
    modes.add_parser("history").add_argument("project")
    modes.add_parser("board").add_argument("key")
    modes.add_parser("portfolio").add_argument("dev", type=Path)
    replay = modes.add_parser("regression")
    replay.add_argument("target")
    replay.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "portfolio":
            import hw_project_index

            print(hw_project_index.render(args.dev))
            return 0
        if args.action in ("record", "chat"):
            raw = sys.stdin.read(8193)
            ledger.require(len(raw) <= 8192)
            if args.action == "record":
                row = json.loads(raw)
                ledger.require(isinstance(row, dict) and row.get("kind") != "decision")
            else:
                row = chat(args.project, args.target, args.reference, args.at, raw)
            result = {"recorded": ledger.record(root, row), "id": row["id"]}
        elif args.action in ("brief", "report"):
            import hw_scores

            try:
                scores = hw_scores.read_records()
            except hw_scores.ScoresError:
                print("Job history unavailable.", file=sys.stderr)
                return 2
            result = report(root, scores)
            if args.action == "brief":
                print("\n".join(digest(result, " ".join(args.words))))
                return 0
        elif args.action == "history":
            rows = ledger.read(root)
            result = [r for r in rows if r["project"] == args.project]
            ids = {r["id"] for r in result}
            errors = []
            result.extend(r for r in receipts(root, rows, errors) if r["target"] in ids)
            if errors:
                print(
                    f"{len(errors)} board(s) unavailable, partial history",
                    file=sys.stderr,
                )
        elif args.action == "board":
            result = snapshot(root, ledger.read(root), args.key)
        else:
            import hw_outcome_regression

            rows = ledger.read(root)
            item = next(
                r for r in rows if r["kind"] == "release" and r["id"] == args.target
            )
            measures = [
                r
                for r in rows
                if r.get("target") == args.target and r["kind"] == "measure"
            ]
            result = {
                "test": str(
                    hw_outcome_regression.generate(item, measures, args.destination)
                )
            }
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        sqlite3.Error,
        StopIteration,
        RecursionError,
    ):
        print(
            "Outcome operation failed. Verify private state, evidence, target and revision.",
            file=sys.stderr,
        )
        return 2
