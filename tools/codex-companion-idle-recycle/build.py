#!/usr/bin/env python3
"""Export the Companion backport plus the idle-recycle patch into a NEW directory; never install it."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess

HERE = Path(__file__).resolve().parent
BACKPORT = HERE.parent / "codex-companion-backport"


def load_backport_builder():
    spec = importlib.util.spec_from_file_location("backport_builder", BACKPORT / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def build(source, output):
    manifest = json.loads((HERE / "manifest.json").read_text())
    if sha(BACKPORT / "manifest.json") != manifest["stacked_on"]["manifest_sha256"]:
        raise ValueError("backport manifest changed; idle-recycle must be rebased on it")
    patch = (HERE / manifest["patch"]["file"]).read_bytes()
    if hashlib.sha256(patch).hexdigest() != manifest["patch"]["sha256"]:
        raise ValueError("patch hash mismatch: idle-recycle.patch")
    builder = load_backport_builder()
    output = builder.build(source, output)  # refuses an existing output, verifies stage 1+2
    try:
        for name, hashes in manifest["files"].items():
            if sha(output / name) != hashes["before"]:
                raise ValueError(f"before preimage/hash mismatch: {name}")
        command = ["git", "-C", str(output), "--git-dir=/dev/null", "apply"]
        subprocess.run(command + ["--check", "-"], input=patch, check=True, capture_output=True)
        subprocess.run(command + ["-"], input=patch, check=True, capture_output=True)
        for name, hashes in manifest["files"].items():
            if sha(output / name) != hashes["after"]:
                raise ValueError(f"after preimage/hash mismatch: {name}")
        (output / "HW_IDLE_RECYCLE_MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n")
    except BaseException:
        shutil.rmtree(output)
        raise
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="local upstream Git checkout containing pinned base")
    parser.add_argument("--output", required=True, type=Path, help="new export directory; parent must already exist")
    args = parser.parse_args()
    print(build(args.source, args.output))


if __name__ == "__main__":
    main()
