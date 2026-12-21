#!/usr/bin/env python3
"""Install one already-reviewed hw-run entrypoint; never touch hooks or settings.

Dry-run by default. An existing different destination is refused, not adopted.
The caller supplies the reviewed commit and owns the source checkout and receipt.
This program does not grant runtime trust or permission to run a model.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

PAYLOAD = ("bin/hw-run", "tools/hw-run/hw_run.py", "tools/hw-run/hw_scores.py", "roster.yaml",
           "tools/hw-run/hw_work_stats.py", "tools/hw-run/skills/ub-mode/SKILL.md")

def git(source, *args):
    return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

def plan(source, home, expected_commit):
    source = Path(source).resolve(strict=True)
    home = Path(home).resolve(strict=True)
    actual = git(source, "rev-parse", "HEAD")
    if actual != expected_commit or len(expected_commit) != 40:
        raise ValueError("source commit does not match exact reviewed commit")
    if git(source, "status", "--porcelain=v1", "--untracked-files=normal"):
        raise ValueError("source checkout is not clean")
    hashes = {}
    for name in PAYLOAD:
        path = source / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("payload must contain regular files")
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    if not os.access(source / "bin/hw-run", os.X_OK):
        raise ValueError("entrypoint is not executable")
    parent = home / ".local/bin"
    if not parent.is_dir() or parent.is_symlink() or parent.resolve() != parent:
        raise ValueError("existing real .local/bin directory required")
    target = parent / "hw-run"
    desired = str(source / "bin/hw-run")
    if target.is_symlink():
        if os.readlink(target) != desired:
            raise ValueError("different existing link: owner recovery required")
        state = "already_present"
    elif target.exists():
        raise ValueError("existing file or directory will not be overwritten")
    else:
        state = "absent"
    return {"schema": "hw-run-link-install.v1", "source_commit": actual,
            "source": str(source), "target": str(target), "link": desired,
            "preimage": state, "payload_sha256": hashes, "applied": False}

def fsync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def durable_new_json(path, value):
    # Publish only complete, fsynced JSON. Hard-link creation is atomic and refuses
    # an existing destination (including symlinks); no evidence is overwritten.
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=".hw-run-receipt-", dir=path.parent)
    published = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
        published = True
        fsync_directory(path.parent)
    except BaseException:
        # If publication succeeded but durability failed, remove only our exact
        # inode, not a concurrent replacement or any pre-existing evidence.
        if published:
            try:
                own, current = os.lstat(temporary), path.lstat()
                if (own.st_dev, own.st_ino) == (current.st_dev, current.st_ino):
                    path.unlink()
                    fsync_directory(path.parent)
            except OSError:
                pass  # propagate original failure; caller must reconcile
        raise
    finally:
        os.unlink(temporary)



def install(source, home, expected_commit, receipt, apply=False):
    evidence = plan(source, home, expected_commit)
    if not apply:
        return evidence
    receipt = Path(receipt)
    result_path = receipt.with_name(receipt.name + ".result")
    if result_path.exists() or result_path.is_symlink():
        raise ValueError("result receipt already exists")
    durable_new_json(receipt, evidence)  # immutable preimage, never truncated
    target = Path(evidence["target"])
    created_inode = None
    try:
        if evidence["preimage"] == "absent":
            os.symlink(evidence["link"], target)  # atomic, no overwrite
            created_inode = target.lstat().st_ino
            fsync_directory(target.parent)
        if not target.is_symlink() or os.readlink(target) != evidence["link"]:
            raise ValueError("installation readback failed")
        evidence["applied"] = True
        evidence["rollback"] = "Remove only the newly created exact link after ownership/inode readback; no hooks or settings changed."
        durable_new_json(result_path, evidence)
    except BaseException:
        # Undo only the link created by this invocation, never an old/concurrent link.
        if (created_inode is not None and target.is_symlink()
                and target.lstat().st_ino == created_inode
                and os.readlink(target) == evidence["link"]):
            target.unlink()
            fsync_directory(target.parent)
        raise
    return evidence

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", required=True)
    p.add_argument("--home", required=True)
    p.add_argument("--expected-commit", required=True)
    p.add_argument("--receipt", required=True)
    p.add_argument("--apply", action="store_true")
    a = p.parse_args()
    print(json.dumps(install(a.source, a.home, a.expected_commit, a.receipt, a.apply), sort_keys=True))

if __name__ == "__main__":
    main()
