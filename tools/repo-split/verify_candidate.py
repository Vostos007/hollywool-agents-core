"""Reproduce the offline review tree from a private commit. Never publish or run its contents."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def git(*args, data=None, index=None):
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.run(["git", *args], input=data, stdout=subprocess.PIPE,
                          env=env, check=True).stdout


def candidate_blob(entry, sources):
    source = entry["source"]
    if source is None:
        data = entry["example"].encode()
    else:
        mode, oid = sources[source]
        if mode != entry["mode"] or mode not in ("100644", "100755"):
            raise ValueError(f"source mode changed: {source}")
        if oid != entry.get("original", entry["blob"]):
            raise ValueError(f"source changed: {source}")
        if "replace_lines" not in entry:
            return oid
        lines = git("cat-file", "blob", oid).decode().splitlines(keepends=True)
        for number, replacement in entry["replace_lines"].items():
            if not 1 <= int(number) <= len(lines):
                raise ValueError("invalid line number")
            lines[int(number) - 1] = replacement
        data = "".join(lines).encode()
    if git("hash-object", "--stdin", data=data).decode().strip() != entry["blob"]:
        raise ValueError("replacement differs from reviewed content")
    return git("hash-object", "-w", "--stdin", data=data).decode().strip()


def verify(rev):
    commit = git("rev-parse", "--verify", "--end-of-options", rev + "^{commit}").decode().strip()
    sources = {}
    for record in git("ls-tree", "-rz", "--full-tree", commit).split(b"\0"):
        if record:
            meta, name = record.split(b"\t", 1)
            mode, _, oid = meta.decode().split()
            sources[os.fsdecode(name)] = (mode, oid)
    plan = json.loads(git("cat-file", "blob", commit + ":config/split/candidate.json"))
    records = []
    for path, entry in plan["paths"].items():
        if (entry["mode"] not in ("100644", "100755") or "\0" in path
                or any(part in ("", ".", "..", ".git") for part in path.split("/"))):
            raise ValueError("invalid target")
        oid = candidate_blob(entry, sources)
        records.append(f"{entry['mode']} blob {oid}\t{path}\0".encode())
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        git("read-tree", "--empty", index=index)
        git("update-index", "-z", "--index-info", data=b"".join(records), index=index)
        tree = git("write-tree", index=index).decode().strip()
    if not records or tree != plan["tree"]:
        raise ValueError("tree differs from the offline candidate")
    return tree


if __name__ == "__main__":
    print(verify(sys.argv[1] if len(sys.argv) > 1 else "HEAD"))
