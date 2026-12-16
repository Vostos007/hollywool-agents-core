"""Reproduce an offline review fixture and reject stale or substituted inputs."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "repo-split/verify_candidate.py"


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.mark.parametrize("change", ["none", "stale", "output", "tree", "mode", "path", "line"])
def test_verify(tmp_path, change):
    git(tmp_path, "init", "-q", "-b", "fixture")
    config = tmp_path / "config/split/candidate.json"
    config.parent.mkdir(parents=True)
    src = tmp_path / "sample"
    src.write_text("demo\n")
    git(tmp_path, "add", "sample")
    tree = git(tmp_path, "write-tree")
    oid = git(tmp_path, "hash-object", "sample")
    src.write_text("source\n")
    original = git(tmp_path, "hash-object", "sample")
    entry = {"source": "sample", "mode": "100644", "original": original,
             "blob": oid, "replace_lines": {"1": "demo\n"}}
    if change == "stale":
        src.write_text("changed\n")
    elif change == "output":
        entry["replace_lines"]["1"] = "different\n"
    elif change == "mode":
        entry["mode"] = "120000"
    elif change == "tree":
        tree = "0" * 40
    elif change == "line":
        entry["replace_lines"] = {"0": "demo\n"}
    target = "../sample" if change == "path" else "sample"
    config.write_text(json.dumps({"tree": tree, "paths": {target: entry}}))
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-qm", "test")
    src.write_text("uncommitted\n")
    before = git(tmp_path, "write-tree")
    result = subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, text=True,
                            capture_output=True, check=False)
    if change == "none":
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == tree
    else:
        assert result.returncode != 0 and "ValueError" in result.stderr
    assert git(tmp_path, "write-tree") == before
    assert src.read_text() == "uncommitted\n"
