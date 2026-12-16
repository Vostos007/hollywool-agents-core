"""Private read-only accounting. Never authorizes publication or test credit."""

import argparse
import collections
import json
import os
import re
import subprocess
import sys


def git(repo, *args):
    return subprocess.check_output(["git", "--no-replace-objects", "-C", repo, *args])


def files(repo, sha):
    if (
        not re.fullmatch("[0-9a-f]{40}", sha)
        or git(repo, "cat-file", "-t", sha) != b"commit\n"
    ):
        raise ValueError("expected a full commit ID")
    entries = {}
    for line in git(repo, "ls-tree", "-rz", "--full-tree", sha).split(b"\0"):
        if line:
            meta, path = line.split(b"\t", 1)
            entries[os.fsdecode(path)] = meta.decode().split()
    if not entries:
        raise ValueError("empty inventory")
    return entries


def fraction(paths, matched):
    private = len(paths - matched)
    return {
        "total": len(paths),
        "private": private,
        "gap": max(0, private - len(paths) // 10),
    }


def report(base, current, repo, hosted, tree):
    original = files(".", base)
    local = files(".", current)
    remote = files(repo, hosted)
    if git(repo, "rev-parse", hosted + "^{tree}").decode().strip() != tree:
        raise ValueError("unexpected public tree")
    config = "config/split/candidate.json"
    if config not in local or local[config][0] != "100644":
        raise ValueError("missing reviewed mapping")
    plan = json.loads(git(".", "show", current + ":" + config))
    mapping = plan["paths"]
    if (
        not isinstance(mapping, dict)
        or plan["tree"] != tree
        or set(mapping) != set(remote)
    ):
        raise ValueError("publication differs from the reviewed plan")
    exact = set()
    for path, entry in remote.items():
        rule = mapping[path]
        source = rule["source"]
        if source is not None and not isinstance(source, str):
            raise ValueError("invalid source")
        if rule["blob"] != entry[2] or rule["mode"] != entry[0]:
            raise ValueError("publication entry mismatch")
        if entry[0] in ("100644", "100755") and source and local.get(source) == entry:
            exact.add(source)
    old, now = set(original), set(local)
    lost = sorted(old - now)
    before = fraction(old, exact)
    after = fraction(now, exact)
    groups = collections.Counter()
    for path in now - exact:
        parts = path.split("/")
        groups[
            "/".join(parts[:2])
            if parts[0] == "tools"
            else parts[0]
            if len(parts) > 1
            else "."
        ] += 1
    return {
        "base": base,
        "revision": current,
        "public": hosted,
        "tree": tree,
        "baseline": before,
        "current": after,
        "lost": lost,
        "added": sorted(now - old),
        "packages": sorted(groups.items(), key=lambda x: (-x[1], x[0])),
        "ready": not (lost or before["gap"] or after["gap"]),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("base", "current", "repo", "hosted", "tree"):
        parser.add_argument(name)
    try:
        print(json.dumps(report(**vars(parser.parse_args())), indent=2))
    except (
        RecursionError,
        ValueError,
        KeyError,
        TypeError,
        OSError,
        subprocess.CalledProcessError,
    ):
        sys.exit(2)
