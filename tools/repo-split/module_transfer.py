"""Generate one offline proposal from complete pinned Git directories. Never publish."""
import argparse
import json
import re
from pathlib import Path

from transfer_packages import package, unique
from verify_candidate import git


def roots_for(spec, names):
    pending, seen, roots = list(names), set(), set()
    while pending:
        name = pending.pop()
        if not isinstance(name, str) or name not in spec:
            raise ValueError("unknown module")
        if name in seen:
            continue
        seen.add(name)
        item = spec[name]
        if (not isinstance(item, dict) or set(item) != {"roots", "requires"}
                or not isinstance(item["requires"], list)
                or not isinstance(item["roots"], list) or not item["roots"]):
            raise ValueError("invalid module")
        pending.extend(item["requires"])
        for root in item["roots"]:
            if (not isinstance(root, str) or "\\" in root
                    or any(p.lower() in ("", ".", "..", ".git") for p in root.split("/"))):
                raise ValueError("invalid module directory")
            roots.add(root + "/")
    if not roots:
        raise ValueError("empty selection")
    return sorted(roots)


def propose(revision, spec, names):
    """Expand declared dependencies including cycles and validate the previous tree."""
    if not re.fullmatch("[0-9a-f]{40}", revision) or git("cat-file", "-t", revision) != b"commit\n":
        raise ValueError("expected an exact commit")
    roots = roots_for(spec, names)
    sources = {}
    for record in git("ls-tree", "-rz", "--full-tree", revision).split(b"\0"):
        if record:
            meta, name = record.split(b"\t", 1)
            mode, _, oid = meta.decode().split()
            sources[name.decode()] = mode, oid
    plan = json.loads(git("cat-file", "blob", revision + ":config/split/candidate.json"),
                      object_pairs_hook=unique)
    entries = plan["paths"]
    if any(e.get("source") is not None and e["source"] not in sources for e in entries.values()):
        raise ValueError("missing prior input")
    if package(entries, sources)[0] != plan["tree"]:
        raise ValueError("prior tree mismatch")
    protected = {e["source"] for dst, e in entries.items() if e["source"] != dst}
    additions = {}
    for prefix in roots:
        members = [p for p in sources if p.startswith(prefix)]
        if not members:
            raise ValueError("missing directory " + prefix)
        for path in members:
            mode, oid = sources[path]
            entry = {"source": path, "blob": oid, "mode": mode}
            if path in protected or entries.get(path, entry) != entry:
                raise ValueError("existing substitution or mapping " + path)
            additions[path] = entry
    entries.update(sorted(additions.items()))
    if len({s.casefold() for s in entries}) != len(entries):
        raise ValueError("case collision")
    plan["tree"] = package(entries, sources)[0]
    return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision")
    parser.add_argument("spec", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("modules", nargs="+")
    args = parser.parse_args()
    spec = json.loads(args.spec.read_bytes(), object_pairs_hook=unique)
    proposal = propose(args.revision, spec, args.modules)
    with args.output.open("x", encoding="utf-8") as out:
        out.write(json.dumps(proposal, ensure_ascii=False, indent=2) + "\n")
    print(proposal["tree"])


if __name__ == "__main__":
    main()
