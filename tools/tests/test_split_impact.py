"""Exercise the CLI against two local Git repositories."""

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "repo-split/split_impact.py"


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True).strip()


def save(root):
    git(root, "add", ".")
    git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@example.org",
        "commit",
        "-qm",
        "example",
    )
    return git(root, "rev-parse", "HEAD")


def test_accounting(tmp_path):
    source, public = tmp_path / "source", tmp_path / "public"
    for repo in (source, public):
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "same").write_text("ok")
        (repo / "removed").write_text("retired")
        (repo / "mode").write_text("mode")
    (source / "variant").write_text("private")
    (public / "variant").write_text("example")
    (public / "mode").chmod(0o755)
    hosted = save(public)
    config = source / "config/split/candidate.json"
    config.parent.mkdir(parents=True)
    tree = git(public, "rev-parse", "HEAD^{tree}")
    mapping = {
        path.name: {
            "source": path.name,
            "blob": git(public, "rev-parse", "HEAD:" + path.name),
            "mode": "100755" if path.name == "mode" else "100644",
        }
        for path in public.iterdir()
        if path.is_file()
    }
    config.write_text(json.dumps({"tree": tree, "paths": mapping}))
    baseline = save(source)
    (source / "removed").unlink()
    (source / "new").write_text("new")
    (source / "more").write_text("more")
    current = save(source)
    args = [
        sys.executable,
        SCRIPT,
        baseline,
        current,
        public,
        hosted,
        git(public, "rev-parse", "HEAD^{tree}"),
    ]
    result = json.loads(subprocess.check_output(args, cwd=source))
    assert result["baseline"] == {"total": 5, "private": 4, "gap": 4}
    assert result["current"] == {"total": 6, "private": 5, "gap": 5}
    assert result["lost"] == ["removed"]
    assert result["added"] == ["more", "new"]
    assert not result["ready"]
    assert (
        subprocess.run([*args[:-1], "0" * 40], cwd=source, check=False).returncode == 2
    )

    for raw in (
        json.dumps({"tree": "0" * 40, "paths": mapping}),
        "[" * 2000 + "]" * 2000,
    ):
        config.write_text(raw)
        args[3] = save(source)
        assert subprocess.run(args, cwd=source, check=False).returncode == 2

    for invalid in (
        {**mapping, "same": 1},
        {**mapping, "same": {}},
        {**mapping, "same": {**mapping["same"], "source": True}},
        list(mapping),
        {**mapping, "same": {**mapping["same"], "blob": "0" * 40}},
        {**mapping, "same": {**mapping["same"], "mode": "100755"}},
        {k: v for k, v in mapping.items() if k != "same"},
    ):
        config.write_text(json.dumps({"tree": tree, "paths": invalid}))
        args[3] = save(source)
        assert subprocess.run(args, cwd=source, check=False).returncode == 2
    config.unlink()
    args[3] = save(source)
    assert subprocess.run(args, cwd=source, check=False).returncode == 2
