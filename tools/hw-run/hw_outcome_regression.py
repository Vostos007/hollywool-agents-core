"""Replay numeric outcome evidence. This does not prove a causal link.

Run with a recorded release ID and the dedicated worktree root.
Preparation writes tests/outcomes/test_outcome_<digest>.{py,json}. Red means
the measured failure still needs correction. Supply fresh numeric measurements
to the generated check_value() in the project's behavior tests.

For publication prepare again with confirmed fixed evidence on main, review
the data for disclosure and commit just that pair on the indicated branch.
Pass --publish OWNER/REPO --head REVIEWED_COMMIT with the same input. It will
push only that exact commit through ordinary hooks and create a draft only.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

_TEST = '''"""Replay the captured measurement. Pass fresh measurements to check_value."""
import json
import math
from pathlib import Path


def check_value(value, guard=None):
    case = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
    assert type(value) in (float, int) and math.isfinite(value)
    if "ceiling" in case:
        assert type(guard) in (float, int) and math.isfinite(guard)
        assert guard <= case["ceiling"]
    if case["direction"] == "lower":
        assert value <= case["threshold"]
    else:
        assert case["direction"] == "higher"
        assert value >= case["threshold"]


def test_observed_outcome():
    case = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
    latest = case.get("fix", case["after"])
    check_value(latest["value"], latest.get("guard"))
'''


def _require(condition):
    if not condition:
        raise ValueError(
            "Missing or inconsistent outcome evidence or repository binding"
        )


def _number(value):
    _require(type(value) in (int, float) and abs(value) <= 1e308)
    return value


def _sha(value):
    _require(isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value))
    return value


def _evidence(item, observations):
    direction = item["direction"]
    threshold = _number(item["threshold"])
    _require(direction in ("higher", "lower"))
    _require(
        all(
            isinstance(item[k], str) and item[k].strip()
            for k in ("project", "id", "metric")
        )
    )
    fingerprint = json.dumps([item[k] for k in ("project", "id", "metric")]).encode()
    case = {
        "key": hashlib.sha256(fingerprint).hexdigest(),
        "direction": direction,
        "threshold": threshold,
    }
    if "ceiling" in item:
        case["ceiling"] = _number(item["ceiling"])
    times = {}
    seen = set()
    for row in observations:
        if row.get("target") != item["id"] or row.get("confirmed") is not True:
            continue
        _require(row.get("project", item["project"]) == item["project"])
        _require(row.get("kind", "measure") == "measure")
        stage = row["stage"]
        _require(stage in ("before", "after", "fix"))
        _require(isinstance(row["id"], str) and row["id"] and row["id"] not in seen)
        seen.add(row["id"])
        _require(isinstance(row["at"], str))
        at = datetime.fromisoformat(row["at"].replace("Z", "+00:00"))
        _require(at.utcoffset() == timedelta(0))
        sha = _sha(row["sha"])
        value = _number(row["value"])
        _require((stage, at) not in seen)
        seen.add((stage, at))
        if stage == "after":
            _require(sha == _sha(item["sha"]))
        if stage in times and at < times[stage]:
            continue
        times[stage] = at
        case[stage] = {"sha": sha, "at": at.isoformat(), "value": value}
        if "ceiling" in case:
            case[stage]["guard"] = _number(row.get("guard"))
    _require(
        "before" in times and "after" in times and times["before"] < times["after"]
    )
    _require(case["before"]["sha"] != case["after"]["sha"])
    if "fix" in times:
        _require(times["after"] < times["fix"] and case["fix"]["sha"] != item["sha"])
    for stage in times:
        value = case[stage]["value"]
        meets = value <= threshold if direction == "lower" else value >= threshold
        if "ceiling" in case:
            meets = meets and case[stage]["guard"] <= case["ceiling"]
        _require(meets == (stage != "after"))
    return case


def _files(case):
    data = json.dumps(case, sort_keys=True, indent=2) + "\n"
    name = "test_outcome_" + hashlib.sha256(data.encode()).hexdigest()[:20]
    return {name + ".py": _TEST, name + ".json": data}


def generate(item, observations, destination: Path) -> Path:
    """Write immutable reduced evidence and a fixed test, never user-authored code."""
    files = _files(_evidence(item, observations))
    destination.mkdir(parents=True, mode=0o700, exist_ok=True)
    _require(not destination.is_symlink())
    for name, body in files.items():
        path = destination / name
        try:
            with os.fdopen(
                os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                "w",
                encoding="utf-8",
            ) as handle:
                handle.write(body)
        except FileExistsError:
            if (
                path.is_symlink()
                or not path.is_file()
                or path.stat().st_mode & 0o077
                or path.read_bytes() != body.encode()
            ):
                raise
    return destination / next(iter(files))


def capture(root, rows):
    """Keep local evidence for the latest measured regression on each release."""
    import hw_outcomes as ledger

    directory = root / "replays"
    stages = defaultdict(dict)
    for row in rows:
        if row["kind"] != "measure" or row["confirmed"] is not True:
            continue
        group = stages[row["target"]]
        previous = group.get(row["stage"])
        if previous is None or ledger.timestamp(row["at"]) > ledger.timestamp(
            previous["at"]
        ):
            group[row["stage"]] = row

    captured = paired = missing = unavailable = 0
    for item in rows:
        if item["kind"] != "release":
            continue
        group = stages.get(item["id"], {})
        after = group.get("after")
        if not after or not ledger.failed(item, after):
            continue
        before = group.get("before")
        if not before or ledger.failed(item, before):
            missing += 1
            continue
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            ledger.private(directory, True)
            generate(item, [before, after], directory)
            captured += 1
            fix = group.get("fix")
            if (
                fix
                and ledger.timestamp(fix["at"]) > ledger.timestamp(after["at"])
                and not ledger.failed(item, fix)
            ):
                generate(item, [before, after, fix], directory)
                paired += 1
        except (OSError, ValueError):
            unavailable += 1
    if not (captured or missing or unavailable):
        return []
    return [
        f"- Private numeric replays: {captured} captured, {paired} paired with a later "
        f"measurement, {missing} missing baseline, {unavailable} unavailable. "
        "Owner decisions remain separate."
    ]


def branch_for(test):
    return "outcome/" + test.stem


def _run(root, *args):
    result = subprocess.run(
        args, cwd=root, check=True, capture_output=True, timeout=600
    )
    text = result.stdout.decode("utf-8")
    return text if args[:2] == ("git", "show") else text.strip()


def publish(item, observations, root: Path, repo: str, head: str) -> str:
    """Require the reviewed, isolated commit and the exact fixed main version."""
    case = _evidence(item, observations)
    _require("fix" in case and _sha(head))
    _require(re.fullmatch(r"[a-zA-Z0-9][\w.-]*/[a-zA-Z0-9][\w.-]*", repo, re.ASCII))
    _require(item["project"] in (repo.lower(), repo.split("/")[1].lower()))
    root = root.resolve()
    _require(
        (root / ".git").is_file()
        and _run(root, "git", "rev-parse", "--show-toplevel") == str(root)
    )
    allowed = {
        prefix + repo + suffix
        for prefix in ("https://github.com/", "git@github.com:")
        for suffix in ("", ".git")
    }
    for flags in ([], ["--push"]):
        _require(
            _run(root, "git", "remote", "get-url", *flags, "--all", "origin") in allowed
        )
    files = _files(case)
    branch = branch_for(Path(next(iter(files))))
    base = case["fix"]["sha"]
    _require(_run(root, "git", "branch", "--show-current") == branch)
    _require(
        _run(root, "git", "rev-list", "--parents", "-1", "HEAD") == f"{head} {base}"
    )
    _require(not _run(root, "git", "status", "--porcelain"))
    paths = {"tests/outcomes/" + name: body for name, body in files.items()}
    changes = _run(root, "git", "diff", "--name-status", base, head).splitlines()
    _require(set(changes) == {"A\t" + path for path in paths})
    for path, body in paths.items():
        _require(
            _run(root, "git", "ls-tree", head, "--", path).startswith("100644 blob ")
        )
        _require(_run(root, "git", "show", head + ":" + path) == body)
    for earlier, later in (("before", "after"), ("after", "fix")):
        _run(
            root,
            "git",
            "merge-base",
            "--is-ancestor",
            case[earlier]["sha"],
            case[later]["sha"],
        )
    prs = json.loads(
        _run(
            root,
            "gh",
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "all",
            "--head",
            branch,
            "--json",
            "url,headRefOid",
        )
    )
    if prs:
        _require(len(prs) == 1 and prs[0]["headRefOid"] == head)
        return prs[0]["url"]
    _require(
        _run(root, "git", "ls-remote", "origin", "refs/heads/main")
        == base + "\trefs/heads/main"
    )
    ref = "refs/heads/" + branch
    existing = _run(root, "git", "ls-remote", "origin", ref)
    _require(existing in ("", head + "\t" + ref))
    if not existing:
        _run(root, "git", "push", "origin", head + ":" + ref)
    body = "Recorded measurements only. No causal inference or live acceptance.\n\n"
    body += "\n".join(
        f"- {k}: {case[k]['value']} at {case[k]['sha']}"
        for k in ("before", "after", "fix")
    )
    body += f"\n- Threshold: {case['threshold']} ({case['direction']} is better)."
    if "ceiling" in case:
        guards = [str(case[k]["guard"]) for k in ("before", "after", "fix")]
        body += f"\n- Guard (maximum {case['ceiling']}): " + " / ".join(guards)
    return _run(
        root,
        "gh",
        "pr",
        "create",
        "--draft",
        "--repo",
        repo,
        "--base",
        "main",
        "--head",
        branch,
        "--title",
        "test: replay measured outcome " + case["key"][:12],
        "--body",
        body,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target")
    parser.add_argument("worktree", type=Path)
    parser.add_argument("--publish", metavar="OWNER/REPO")
    parser.add_argument("--head")
    args = parser.parse_args()
    import hw_outcomes as ledger
    import hw_run

    rows = ledger.read(hw_run.state_dir() / "outcomes")
    item = next(
        (r for r in rows if r["kind"] == "release" and r["id"] == args.target), None
    )
    if not item:
        parser.error("Unknown release")
    observations = [
        r for r in rows if r["kind"] == "measure" and r["target"] == args.target
    ]
    inputs = item, observations
    if args.publish and args.head:
        print(publish(*inputs, args.worktree, args.publish, args.head))
    elif args.publish is None and args.head is None:
        test = generate(*inputs, args.worktree / "tests" / "outcomes")
        print(test, branch_for(test))
    else:
        parser.error("--publish requires --head and vice versa")
