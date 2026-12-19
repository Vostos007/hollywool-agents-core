#!/usr/bin/env python3
"""Export a pinned Companion backport into a NEW directory; never install it."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile


HERE = Path(__file__).resolve().parent


def git(source, *args):
    return subprocess.run(["git", "-C", str(source), *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def verify(root, files, phase):
    for name, hashes in files.items():
        file = root / name
        actual = hashlib.sha256(file.read_bytes()).hexdigest() if file.exists() else None
        if actual != hashes[phase]:
            raise ValueError(f"{phase} preimage/hash mismatch: {name}")


def build(source, output):
    source, output = source.resolve(), output.absolute()
    # Refuse source-tree destinations, including aliases through symlink parents.
    if output.resolve().is_relative_to(source):
        raise ValueError("output must be outside the source checkout")
    manifest = json.loads((HERE / "manifest.json").read_text())
    patches = []
    for item in manifest["patches"]:
        patch = (HERE / item["file"]).read_bytes()
        if hashlib.sha256(patch).hexdigest() != item["sha256"]:
            raise ValueError(f"patch hash mismatch: {item['file']}")
        patches.append(patch)
    if git(source, "rev-parse", manifest["base"] + "^{commit}").decode().strip() != manifest["base"]:
        raise ValueError("pinned base unavailable")
    # git archive reads the immutable object, never the source working tree.
    archive = git(source, "archive", "--format=tar", manifest["base"])
    # Exclusive creation: an existing directory/file/symlink is never overwritten.
    output.mkdir()
    try:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(output, filter="data")
        verify(output, manifest["files"], "before")
        # Suppress discovery of any enclosing repository; apply only in this export.
        command = ["git", "-C", str(output), "--git-dir=/dev/null", "apply"]
        for patch in patches:
            subprocess.run(command + ["--check", "-"], input=patch, check=True, capture_output=True)
            subprocess.run(command + ["-"], input=patch, check=True, capture_output=True)
        verify(output, manifest["files"], "after")
        (output / "HW_BACKPORT_MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n")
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
