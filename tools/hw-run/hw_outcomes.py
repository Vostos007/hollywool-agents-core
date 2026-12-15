"""Private product evidence, separate from job scores, routing and the task queue."""

import fcntl
import json
import math
import os
import re
import stat
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,95}")
SHA = re.compile("[0-9a-f]{40}")
FIELDS = {
    "release": "task sha artifact title benefit metric direction threshold guard ceiling days risk",
    "decision": "target verdict source",
    "signal": "target reason source",
    "unassigned": "reason source",
    "link": "target signal",
    "measure": "target stage sha value guard confirmed",
    "prediction": "target verdict source",
}
VERDICTS = {"accept", "return", "partial", "unknown"}
LIMIT = 16 * 1024 * 1024


def now():
    return datetime.now(timezone.utc)


def require(ok):
    if not ok:
        raise ValueError("Invalid evidence or attribution")


def timestamp(value):
    require(isinstance(value, str) and value.endswith("Z"))
    return datetime.fromisoformat(value[:-1] + "+00:00")


def number(value):
    return type(value) in (float, int) and abs(value) < 1e18 and math.isfinite(value)


def validate(row, history):
    require(isinstance(row, dict) and isinstance(row.get("kind"), str))
    kind = row["kind"]
    require(
        kind in FIELDS
        and set(row) == set(FIELDS[kind].split()) | {"kind", "id", "project", "at"}
    )
    for key in ("id", "project", "target"):
        if key in row:
            require(isinstance(row[key], str) and SLUG.fullmatch(row[key]))
    at = timestamp(row["at"])
    require(at <= now())
    if "sha" in row:
        require(isinstance(row["sha"], str) and SHA.fullmatch(row["sha"]))
    if kind == "release":
        require(
            isinstance(row["task"], str)
            and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", row["task"])
        )
        for key in ("artifact", "title", "benefit", "metric", "guard"):
            value = row[key]
            require(
                isinstance(value, str)
                and value.strip()
                and value.isprintable()
                and len(value) <= 240
            )
        require(type(row["days"]) is int and 1 <= row["days"] <= 3650)
        require(row["direction"] in ("lower", "higher") and type(row["risk"]) is bool)
        require(number(row["ceiling"]) and number(row["threshold"]))
        return
    if kind in ("signal", "unassigned"):
        require(row["source"] in ("customer", "staff", "owner", "monitor"))
        require(
            row["reason"]
            in ("bug", "color", "speed", "question", "reopened", "correction", "other")
        )
        if kind == "unassigned":
            return
    item = next(
        (r for r in history if r["kind"] == "release" and r["id"] == row["target"]),
        None,
    )
    require(item and row["project"] == item["project"])
    if kind == "measure" and row["stage"] == "before":
        require(at < timestamp(item["at"]))
    else:
        require(at >= timestamp(item["at"]))
    if kind == "measure":
        require(row["stage"] in ("before", "after", "fix"))
        require(
            not any(
                r["kind"] == "measure"
                and r["target"] == item["id"]
                and timestamp(r["at"]) == at
                and r["confirmed"]
                and row["confirmed"]
                for r in history
            )
        )
        require((row["stage"] == "after") == (row["sha"] == item["sha"]))
        require(
            type(row["confirmed"]) is bool
            and number(row["value"])
            and number(row["guard"])
        )
    elif kind == "link":
        original = next(
            (
                r
                for r in history
                if r["id"] == row["signal"] and r["kind"] == "unassigned"
            ),
            None,
        )
        require(original and original["project"] == item["project"])
        require(timestamp(item["at"]) <= timestamp(original["at"]) <= at)
        require(not any(r.get("signal") == row["signal"] for r in history))
    elif kind == "signal":
        return
    else:
        require(row["verdict"] in tuple(VERDICTS))
        if kind == "prediction":
            require(row["source"] == "judge")
            require(
                not any(
                    r.get("target") == item["id"]
                    and (
                        r["kind"] == "prediction"
                        or (r["kind"] == "decision" and r["verdict"] != "unknown")
                    )
                    for r in history
                )
            )
        else:
            require(row["source"] == "chat")


def private(path, directory=False):
    meta = path.lstat()
    require((stat.S_ISDIR if directory else stat.S_ISREG)(meta.st_mode))
    require(meta.st_uid == os.getuid() and not meta.st_mode & 0o077)


def read(root):
    if not root.exists():
        return []
    private(root, True)
    path = root / "history.jsonl"
    if not path.exists():
        return []
    private(path)
    require(path.stat().st_size <= LIMIT)
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def record(root, row):
    """Append by atomic replacement under a directory lock. IDs are immutable source receipts."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private(root, True)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        history = read(root)
        require(isinstance(row, dict) and "logged" not in row)
        for old in history:
            if old["id"] == row.get("id"):
                require({k: v for k, v in old.items() if k != "logged"} == row)
                return False
        validate(row, history)
        if row["kind"] == "prediction" and (root / "boards").exists():
            ledger_boards = root / "boards"
            private(ledger_boards, True)
            for batch in ledger_boards.iterdir():
                private(batch, True)
                packet = batch / "packet.json"
                private(packet)
                require(row["target"] not in json.loads(packet.read_bytes())["order"])
        history.append(dict(row, logged=now().isoformat().replace("+00:00", "Z")))
        data = "".join(
            json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in history
        ).encode()
        require(len(data) <= LIMIT)
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, root / "history.jsonl")
        os.fsync(fd)
        return True
    finally:
        os.close(fd)


def returns(items, scores):
    """Jobs can predate release. Never infer product acceptance from merges."""
    targets = defaultdict(list)
    for r in items:
        targets[r["project"], r["task"]].append(r["id"])
    jobs, back = job_evidence(scores)
    return Counter(
        targets[jobs[j]][0] for j in back if j in jobs and len(targets[jobs[j]]) == 1
    )


def job_evidence(scores):
    jobs = {}
    back = set()
    for r in scores:
        if not r.get("job_id") or r.get("source") in ("pr_merge", "pr_sequence"):
            continue
        if r["kind"] == "run":
            jobs[r["job_id"]] = (str(r.get("repo")).lower(), r.get("task_id"))
        elif r["kind"] == "verdict" and r.get("verdict") == "return":
            back.add(r["job_id"])
        elif r["kind"] == "verdict" and r.get("verdict") == "accept":
            back.discard(r["job_id"])
    return jobs, back


def failed(item, row):
    missed = (
        row["value"] > item["threshold"]
        if item["direction"] == "lower"
        else row["value"] < item["threshold"]
    )
    return row["guard"] > item["ceiling"] or missed


def summary(rows, scores=()):
    releases = [r for r in rows if r["kind"] == "release"]
    weak = returns(releases, scores)
    by_target = defaultdict(list)
    for r in rows:
        if "target" in r:
            by_target[r["target"]].append(r)
    result = []
    for item in releases:
        due = timestamp(item["at"]) + timedelta(days=item["days"])
        status = "due" if now() >= due else "observing"
        measures = {}
        breaches = signals = 0
        observations = [
            r
            for r in by_target[item["id"]]
            if r["kind"] == "measure" and r["confirmed"] and r["stage"] != "before"
        ]
        latest = max(observations, key=lambda r: timestamp(r["at"]), default=None)
        barrier = timestamp(item["at"])
        for r in by_target[item["id"]]:
            if r["kind"] in ("signal", "link"):
                signals += 1
                # A decision made before disclosure cannot acknowledge the
                # problem, even if it is imported later than the report.
                barrier = max(barrier, timestamp(r["at"]), timestamp(r["logged"]))
                status = "recheck"
            elif r["kind"] == "decision" and r["verdict"] != "unknown":
                if timestamp(r["at"]) >= barrier:
                    status = r["verdict"]
                    barrier = timestamp(r["at"])
            elif r["kind"] == "measure" and r["confirmed"]:
                stage = r["stage"]
                if stage not in measures or timestamp(r["at"]) >= timestamp(
                    measures[stage]["at"]
                ):
                    measures[stage] = r
                if stage == "before":
                    continue
                bad = r["guard"] > item["ceiling"]
                breaches += bad
                if r is latest and failed(item, r):
                    barrier = max(barrier, timestamp(r["at"]))
                    status = "recheck"
        result.append(
            dict(
                item,
                status="recheck"
                if latest is not None and failed(item, latest)
                else status,
                latest_value=latest["value"] if latest is not None else None,
                missed=latest is not None and failed(item, latest),
                due=due.date().isoformat(),
                effect_due=now() >= due and "after" not in measures,
                measured_guard={k: v["guard"] for k, v in measures.items()},
                signals=signals,
                guard_breaches=breaches,
                guard_active=latest is not None and latest["guard"] > item["ceiling"],
                job_returns=weak[item["id"]],
                values={k: v["value"] for k, v in measures.items()},
            )
        )
    return result
