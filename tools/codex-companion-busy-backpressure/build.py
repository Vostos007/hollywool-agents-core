#!/usr/bin/env python3
"""Export the pinned Companion backports; never install or edit source."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess

HERE = Path(__file__).resolve().parent


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(source, output):
    manifest = json.loads((HERE / "manifest.json").read_text())
    dependency = (HERE / manifest["dependency"]["package"]).resolve()
    for name, key in (("build.py", "builder_sha256"), ("manifest.json", "manifest_sha256")):
        if digest(dependency / name) != manifest["dependency"][key]:
            raise ValueError(f"dependency hash mismatch: {name}")
    patch = (HERE / manifest["patch"]["file"]).read_bytes()
    if hashlib.sha256(patch).hexdigest() != manifest["patch"]["sha256"]:
        raise ValueError("runtime patch hash mismatch")
    for name, expected in manifest["payload"].items():
        if digest(HERE / "payload" / name) != expected:
            raise ValueError(f"payload hash mismatch: {name}")
    containment = manifest["containment"]
    for name, expected in containment["files"].items():
        if digest(HERE / "containment" / name) != expected:
            raise ValueError(f"containment hash mismatch: {name}")
    containment_patch = (HERE / "containment" / containment["patch"]).read_bytes()
    if hashlib.sha256(containment_patch).hexdigest() != containment["patch_sha256"]:
        raise ValueError("containment patch hash mismatch")
    auth = manifest["auth_status"]
    for name, expected in auth["files"].items():
        if digest(HERE / "auth-status" / name) != expected:
            raise ValueError(f"auth status hash mismatch: {name}")
    auth_patch = (HERE / "auth-status" / auth["patch"]).read_bytes()
    if hashlib.sha256(auth_patch).hexdigest() != auth["patch_sha256"]:
        raise ValueError("auth status patch hash mismatch")
    hold = manifest["release_hold"]
    for name, expected in hold["files"].items():
        if digest(HERE / "release-hold" / name) != expected:
            raise ValueError(f"release hold hash mismatch: {name}")
    hold_patch = (HERE / "release-hold" / hold["patch"]).read_bytes()
    fixture_patch = (HERE / "release-hold" / hold["fixture_patch"]).read_bytes()
    if hashlib.sha256(hold_patch).hexdigest() != hold["patch_sha256"]:
        raise ValueError("release hold patch hash mismatch")
    if hashlib.sha256(fixture_patch).hexdigest() != hold["fixture_patch_sha256"]:
        raise ValueError("release hold fixture patch hash mismatch")
    spec = importlib.util.spec_from_file_location("subscription_backport_builder", dependency / "build.py")
    base = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(base)
    # The dependency owns exclusive creation and refusal of source/existing paths.
    output = base.build(Path(source), Path(output))
    try:
        base.verify(output, manifest["runtime"], "before")
        command = ["git", "-C", str(output), "--git-dir=/dev/null", "apply"]
        subprocess.run(command + ["--check", "-"], input=patch, check=True, capture_output=True)
        subprocess.run(command + ["-"], input=patch, check=True, capture_output=True)
        base.verify(output, manifest["runtime"], "after")
        base.verify(output, containment["runtime"], "before")
        subprocess.run(command + ["--check", "-"], input=containment_patch, check=True, capture_output=True)
        subprocess.run(command + ["-"], input=containment_patch, check=True, capture_output=True)
        base.verify(output, containment["runtime"], "after")
        base.verify(output, auth["runtime"], "before")
        subprocess.run(command + ["--check", "-"], input=auth_patch, check=True, capture_output=True)
        subprocess.run(command + ["-"], input=auth_patch, check=True, capture_output=True)
        base.verify(output, auth["runtime"], "after")
        base.verify(output, {name: {"after": sha} for name, sha in auth["sources"].items()}, "after")
        base.verify(output, hold["runtime"], "before")
        subprocess.run(command + ["--check", "-"], input=hold_patch, check=True, capture_output=True)
        subprocess.run(command + ["-"], input=hold_patch, check=True, capture_output=True)
        base.verify(output, hold["runtime"], "after")
        for name in manifest["payload"]:
            target = output / name
            if target.exists() or target.is_symlink():
                raise ValueError(f"payload destination already exists: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(HERE / "payload" / name, target)
        base.verify(output, hold["fixtures"], "before")
        subprocess.run(command + ["--check", "-"], input=fixture_patch, check=True, capture_output=True)
        subprocess.run(command + ["-"], input=fixture_patch, check=True, capture_output=True)
        base.verify(output, hold["fixtures"], "after")
        for name in hold["files"]:
            target = output / "tests" / "hw-release-hold" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(HERE / "release-hold" / name, target)
        # Preserve the reviewed originals and relocatable tests in each export.
        test_root = output / "tests" / "hw-containment"
        if test_root.exists() or test_root.is_symlink():
            raise ValueError("containment test destination already exists")
        for name in containment["files"]:
            target = test_root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(HERE / "containment" / name, target)
        auth_test_root = output / "tests" / "hw-auth-status"
        if auth_test_root.exists() or auth_test_root.is_symlink():
            raise ValueError("auth status test destination already exists")
        for name in auth["files"]:
            target = auth_test_root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(HERE / "auth-status" / name, target)
        (output / "HW_BUSY_BACKPRESSURE_MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n")
    except BaseException:
        # base.build returned successfully: only this newly owned export is removed.
        shutil.rmtree(output)
        raise
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(build(args.source, args.output))
