"""Offline batch transfer against real Git objects."""

import json
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "repo-split"))
    import transfer_packages as mod

    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-q", "-b", "fixture")
    entries = {}
    for path in ("a/example", "a/second", "b/demo"):
        p = Path(path)
        p.parent.mkdir(exist_ok=True)
        p.write_text(path)
        entries[path] = {
            "source": path,
            "blob": git("hash-object", path),
            "mode": "100644",
        }
    git("add", ".")
    tree = git("write-tree")
    config = Path("config/split/candidate.json")
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"tree": tree, "paths": entries}))
    Path("docs").mkdir()
    Path("docs/agents-split-inventory.csv").write_text(
        "path,source_blob,required_action\n"
    )
    git("add", ".")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-qm",
        "test",
    )
    Path("b/demo").write_text("private change")
    return mod, tree, tmp_path / "out"


def test_recover_only_failed_package(repo, monkeypatch):
    mod, tree, out = repo
    original = mod.package
    seen = []

    def interrupted(entries, sources):
        seen.append(tuple(entries))
        if len(seen) == 1:
            raise OSError("transient")
        return original(entries, sources)

    monkeypatch.setattr(mod, "package", interrupted)
    result = mod.transfer("HEAD", tree, out)
    assert seen == [("a/example", "a/second"), ("b/demo",), ("a/example", "a/second")]
    assert result["verified"] == tree and not result["errors"]
    assert result["private"] == 2 and not result["meets_target"]
    assert (out / "snapshot/b/demo").read_text() == "b/demo"
    assert not (out / "snapshot/config").exists()
    with pytest.raises(FileExistsError):
        mod.transfer("HEAD", tree, out)


@pytest.mark.parametrize(
    "failure",
    [
        "substitute",
        "case",
        "inventory",
        "stale",
        "pin",
        "missing",
        "corrupt",
        "path",
        "duplicate",
    ],
)
def test_no_partial_output(repo, monkeypatch, failure):
    mod, tree, out = repo
    if failure == "pin":
        tree = "0" * 40
    elif failure == "corrupt":
        real = mod.git

        def corrupt(*args, **kwargs):
            data = real(*args, **kwargs)
            return data[:-3] if args == ("cat-file", "--batch") else data

        monkeypatch.setattr(mod, "git", corrupt)
    else:
        config = Path("config/split/candidate.json")
        plan = json.loads(config.read_text())
        if failure == "substitute":
            item = plan["paths"]["a/example"]
            item["original"] = item["blob"]
            item["blob"] = plan["paths"]["b/demo"]["blob"]
        elif failure == "inventory":
            Path("docs/agents-split-inventory.csv").write_text(
                "path,source_blob,required_action\na,b,c\na,b,d\n"
            )
        elif failure == "case":
            plan["paths"]["A/Example"] = plan["paths"]["a/example"]
        elif failure == "stale":
            Path("a/example").write_text("changed")
        elif failure == "missing":
            del plan["paths"]["a/example"]
        elif failure == "path":
            plan["paths"]["../escape"] = plan["paths"].pop("a/example")
        config.write_text(json.dumps(plan))
        if failure == "duplicate":
            config.write_text('{"tree":"x",' + config.read_text()[1:])
        mod.git("add", "config", "a", "docs")
        mod.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-qm",
            "edit",
        )
    with pytest.raises(ValueError):
        mod.transfer("HEAD", tree, out)
    assert not (out / "snapshot").exists()
    if failure == "stale":
        report = json.loads((out / "report.json").read_text())
        assert "a" in report["errors"] and "b" in report["packages"]


def test_cli_status(repo):
    mod, tree, out = repo
    cmd = [
        sys.executable,
        mod.__file__,
        "HEAD",
        "--expect-tree",
        tree,
        "--output",
        str(out),
    ]
    assert subprocess.run(cmd, check=False).returncode == 0
    assert (out / "snapshot").exists()
    assert subprocess.run(cmd, check=False).returncode == 2


@pytest.mark.parametrize(
    "finding",
    ["signal", "depends", "conflict", "unreviewed", "unclassified", "unknown"],
)
def test_share_never_hides_release_errors(repo, finding):
    mod, tree, _ = repo
    report = {"rev": tree, "public": 1, "findings": [{"check": "oversized"}]}
    mod.check_release(report, tree, 1)
    with pytest.raises(ValueError):
        mod.check_release(report, tree, 2)
    with pytest.raises(ValueError):
        mod.check_release(report, "0" * 40, 1)
    report["findings"].append({"check": finding})
    with pytest.raises(ValueError):
        mod.check_release(report, tree, 1)
    report["findings"] = []
    mod.check_release(report, tree, 0)
    with pytest.raises(ValueError):
        mod.check_release(report, tree, 1)


def test_real_release_uses_committed_rules_and_exact_pin(repo, monkeypatch):
    mod, tree, out = repo
    root = Path.cwd()
    meta = root / ".github"
    meta.mkdir()
    (meta / "repo-split.conf").write_text(
        "PUBLIC_REPO=example/demo\nSCHEME=snapshot\nPREFIX=.\nINCLUDE=a\nINCLUDE=b\n"
    )
    (meta / "repo-split.deny").write_text("forbidden-marker\n")
    decisions = meta / "repo-split.decisions"
    entries = json.loads(Path("config/split/candidate.json").read_text())["paths"]
    decisions.write_text(
        "private\t.github/\tconfiguration\nprivate\tdocs/\tinternal\nprivate\tconfig/\tinternal\n"
        + "".join(
            f"public\t{path}\t{item['blob']}\t-\ttest fixture\n"
            for path, item in entries.items()
        )
    )

    def commit():
        mod.git("add", ".github")
        mod.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-qm",
            "audit",
        )

    commit()
    monkeypatch.setenv("REPO_SPLIT_CONF_PATH", "wrong")
    out.mkdir()
    mod.audit_export(root, tree, out)
    assert (out / "audited-revision").read_bytes() == mod.git("rev-parse", "HEAD")
    for failure in ("pin", "review"):
        target = root / failure
        target.mkdir()
        if failure == "review":
            decisions.write_text("private\t.github/\tconfiguration\n")
            commit()
        with pytest.raises(ValueError):
            mod.audit_export(root, tree if failure == "review" else "0" * 40, target)
        assert not (target / "audited-revision").exists()
