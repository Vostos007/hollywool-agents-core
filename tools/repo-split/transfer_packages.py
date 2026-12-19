"""Stage pinned offline packages. No transport, checkout filters or publication."""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from verify_candidate import candidate_blob, git


def component(path):
    parts = path.split("/")
    return "/".join(parts[:2]) if parts[0] == "tools" else parts[0]


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def build(records):
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        git("read-tree", "--empty", index=index)
        git("update-index", "-z", "--index-info", data=b"".join(records), index=index)
        tree = git("write-tree", index=index).decode().strip()
        actual = git("ls-tree", "-rz", "--full-tree", tree).split(b"\0")
        if sorted(actual[:-1]) != sorted(record[:-1] for record in records):
            raise ValueError("incomplete tree")
        return tree


def check_prior_inputs(entries, sources):
    """Report all changed inputs in this group without updating any decision."""
    issues = set()
    for entry in entries.values():
        name = entry["source"]
        if name is None:
            continue
        if not isinstance(name, str) or not name:
            raise ValueError("invalid input name")
        if name not in sources:
            issues.add((name, "missing"))
            continue
        if sources[name][0] != entry["mode"]:
            issues.add((name, "mode changed"))
        if sources[name][1] != entry.get("original", entry["blob"]):
            issues.add((name, "content changed"))
    if issues:
        details = "\n".join(f"{kind}: {ascii(name)}" for name, kind in sorted(issues))
        raise ValueError("Prior inputs require review:\n" + details)


def verified_records(entries, sources):
    check_prior_inputs(entries, sources)
    records = []
    for path, entry in entries.items():
        if (
            entry["mode"] not in ("100644", "100755")
            or "\0" in path
            or "\\" in path
            or any(p.lower() in ("", ".", "..", ".git") for p in path.split("/"))
        ):
            raise ValueError("invalid destination")
        oid = candidate_blob(entry, sources)
        if oid != entry["blob"]:
            raise ValueError("unverified replacement")
        records.append(f"{entry['mode']} blob {oid}\t{path}\0".encode())
    return records


def package(entries, sources):
    records = verified_records(entries, sources)
    return build(records), records


def atomic_save(path, report):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        json.dump(report, tmp, indent=2)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def recover(previous, commit, pin, groups, sources):
    # Reports are hints only. Revalidate each source and the actual Git tree.
    data = json.loads((previous / "report.json").read_bytes(), object_pairs_hook=unique)
    if data["commit"] != commit or data["expected"] != pin:
        raise ValueError("stale progress")
    for name, receipt in data["packages"].items():
        oid = receipt["tree"]
        if not re.fullmatch("[0-9a-f]{40}", oid) or name not in groups:
            raise ValueError("invalid receipt")
        records = verified_records(groups[name], sources)
        try:
            actual = git("ls-tree", "-rz", "--full-tree", oid).split(b"\0")
        except subprocess.CalledProcessError:
            continue  # garbage-collected intermediate object
        if sorted(actual) != sorted([r[:-1] for r in records] + [b""]):
            raise ValueError("mismatched receipt")
        yield name, {"tree": oid, "files": len(records), "recovered": True}, records



def materialize(entries, output):
    ids = [e["blob"] for e in entries.values()]
    stream = io.BytesIO(
        git("cat-file", "--batch", data="".join(i + "\n" for i in ids).encode())
    )
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        root = Path(tmp) / "snapshot"
        root.mkdir(mode=0o700)
        for path, entry in entries.items():
            oid, kind, size = stream.readline().split()
            data = stream.read(int(size))
            digest = hashlib.sha1(b"blob " + size + b"\0" + data).hexdigest()
            if (
                kind != b"blob"
                or oid.decode() != entry["blob"]
                or digest != entry["blob"]
                or stream.read(1) != b"\n"
            ):
                raise ValueError("invalid batch content")
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as file:
                file.write(data)
            target.chmod(int(entry["mode"], 8) & 0o777)
            if target.read_bytes() != data:
                raise ValueError("write mismatch")
        if stream.read():
            raise ValueError("unexpected batch content")
        root.rename(output / "snapshot")


def transfer(rev, pin, output, resume_from=None):
    if not re.fullmatch("[0-9a-f]{40}", pin):
        raise ValueError("expected full tree id")
    commit = (
        git("rev-parse", "--verify", "--end-of-options", rev + "^{commit}")
        .decode()
        .strip()
    )
    plan = json.loads(
        git("cat-file", "blob", commit + ":config/split/candidate.json"),
        object_pairs_hook=unique,
    )
    entries = plan["paths"]
    if not entries or plan["tree"] != pin:
        raise ValueError("unapproved tree")
    inventory = git("cat-file", "blob", commit + ":docs/agents-split-inventory.csv")
    rows = csv.DictReader(io.StringIO(inventory.decode()))
    required = {"path", "source_blob", "required_action"}
    if not required.issubset(rows.fieldnames or ()):
        raise ValueError("invalid inventory columns")
    proposals = {}
    for row in rows:
        if not all(row[k] for k in required) or row["path"] in proposals:
            raise ValueError("invalid inventory row")
        proposals[row["path"]] = row
    if len({path.casefold() for path in entries}) != len(entries):
        raise ValueError("case collision")
    sources = {}
    for record in git("ls-tree", "-rz", "--full-tree", commit).split(b"\0"):
        if record:
            meta, name = record.split(b"\t", 1)
            mode, _, oid = meta.decode().split()
            sources[os.fsdecode(name)] = (mode, oid)
    groups = defaultdict(dict)
    for path, entry in entries.items():
        groups[component(path)][path] = entry
    output.mkdir(mode=0o700)
    receipts, records, failures = {}, [], {}
    report = {
        "commit": commit,
        "expected": pin,
        "packages": receipts,
        "errors": failures,
    }

    def save():
        atomic_save(output / "report.json", report)

    if resume_from is not None:
        for name, receipt, batch in recover(resume_from, commit, pin, groups, sources):
            receipts[name] = receipt
            records.extend(batch)
    save()
    pending = [name for name in groups if name not in receipts]
    for attempt in (1, 2):
        retry = []
        for name in pending:
            try:
                tree, batch = package(groups[name], sources)
            except (
                OSError,
                subprocess.CalledProcessError,
                KeyError,
                ValueError,
                TypeError,
            ) as err:
                failures[name] = str(err)
                if isinstance(err, (OSError, subprocess.CalledProcessError)):
                    retry.append(name)
            else:
                failures.pop(name, None)
                receipts[name] = {"tree": tree, "files": len(batch), "attempt": attempt}
                records.extend(batch)
            save()
        pending = retry
    if failures or build(records) != pin:
        raise ValueError("incomplete or changed packages")
    originals = {
        e["source"]
        for e in entries.values()
        if e["source"] and sources[e["source"]][1] == e["blob"]
    }
    reasons = Counter()
    with (output / "remaining.jsonl").open("x") as file:
        for path in sorted(sources.keys() - originals):
            row = proposals.get(path)
            reason = (
                row["required_action"]
                if row and row["source_blob"] == sources[path][1]
                else "new or changed input"
            )
            reasons[reason] += 1
            print(
                json.dumps([component(path), path, sources[path][1], reason]), file=file
            )
    report.update(
        total=len(sources),
        private=len(sources) - len(originals),
        remaining=reasons,
        meets_target=10 * (len(sources) - len(originals)) <= len(sources),
    )
    save()
    materialize(entries, output)
    report["verified"] = pin
    save()
    return report


def check_release(report, revision, status):
    """The 10% target is informational only for reviewed packages."""
    findings = report["findings"]
    if (
        report["rev"] != revision
        or not report["public"]
        or not isinstance(findings, list)
        or status != int(bool(findings))
        or any(item["check"] != "oversized" for item in findings)
    ):
        raise ValueError("package audit failed")


def audit_export(repo, pin, output):
    """Bind the audit and the export list to the same immutable revision and external pin."""
    scripts = Path(__file__).resolve().parent
    repo = repo.resolve()
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("REPO_SPLIT_", "GIT_"))
    }
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    revision = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD^{commit}"],
        text=True,
        env=env,
    ).strip()
    report = output / "audit.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(scripts / "audit.py"),
            str(repo),
            "--rev",
            revision,
            "--report",
            str(report),
        ],
        check=False,
        env=env,
    )
    if proc.returncode not in (0, 1):
        raise ValueError("audit did not finish")
    check_release(
        json.loads(report.read_bytes(), object_pairs_hook=unique),
        revision,
        proc.returncode,
    )
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        for key, suffix in (("REPO_SPLIT_CONF", "conf"), ("REPO_SPLIT_DENY", "deny")):
            path = scratch / suffix
            path.write_bytes(
                subprocess.check_output(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "cat-file",
                        "blob",
                        revision + ":.github/repo-split." + suffix,
                    ],
                    env=env,
                )
            )
            env[key] = str(path)
        listing = scratch / "list"
        listing.mkdir()
        subprocess.run(
            [str(scripts / "export.sh"), "list", revision, str(listing)],
            cwd=repo,
            env=env,
            check=True,
        )
        if (listing / "tree").read_text().strip() != pin:
            raise ValueError("export differs from reviewed package")
    (output / "audited-revision").write_text(revision + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision")
    parser.add_argument("--expect-tree", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--check-export", type=Path, help="audit a prepared snapshot repository"
    )
    parser.add_argument("--resume-from", type=Path)
    args = parser.parse_args()
    try:
        result = transfer(args.revision, args.expect_tree, args.output, args.resume_from)
        if args.check_export:
            audit_export(args.check_export, args.expect_tree, args.output)
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        csv.Error,
        subprocess.CalledProcessError,
    ) as error:
        print("Offline staging failed:", type(error).__name__, file=sys.stderr)
        raise SystemExit(2) from None
    print(
        len(result["packages"]),
        "packages staged offline,",
        result["private"],
        "of",
        result["total"],
        "source paths remain private",
    )
    if not result["meets_target"]:
        print(
            "Private share exceeds the 10% goal. Continue with the next reviewed package."
        )
