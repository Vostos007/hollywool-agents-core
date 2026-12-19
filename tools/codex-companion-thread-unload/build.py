#!/usr/bin/env python3
"""Export idle-recycle plus thread-unload into a new directory, without installation."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess

HERE = Path(__file__).resolve().parent
IDLE = HERE.parent / "codex-companion-idle-recycle"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def build(source, output):
    manifest = json.loads((HERE / "manifest.json").read_text())
    if sha(IDLE / "manifest.json") != manifest["stacked_on"]["manifest_sha256"]:
        raise ValueError("idle-recycle manifest changed")
    patch = (HERE / manifest["patch"]["file"]).read_bytes()
    if hashlib.sha256(patch).hexdigest() != manifest["patch"]["sha256"]:
        raise ValueError("patch hash mismatch")
    spec = importlib.util.spec_from_file_location("idle_builder", IDLE / "build.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    output = builder.build(source, output)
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
        (output / "HW_THREAD_UNLOAD_MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n")
    except BaseException:
        shutil.rmtree(output)
        raise
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(build(args.source, args.output))


if __name__ == "__main__":
    main()
