"""Whole-directory transfer against a temporary Git repository."""
import json
import os
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    import module_transfer as mod
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.chdir(tmp_path)

    def commit():
        subprocess.run(["git", "add", "."], check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                        "commit", "-qm", "snapshot"], check=True)
        return mod.git("rev-parse", "HEAD").decode().strip()

    subprocess.run(["git", "init", "-q"], check=True)
    for name in ("base/item", "unit/LICENSE", "unit/sub/logic", "checks/test.py", "private/omit"):
        p = Path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(name)
    plan = Path("config/split/candidate.json")
    plan.parent.mkdir(parents=True)
    plan.write_text(json.dumps({"tree": mod.git("mktree", data=b"").decode().strip(), "paths": {}}))
    return mod, commit, {"unit": {"roots": ["unit", "checks"], "requires": ["base"]},
                         "base": {"roots": ["base"], "requires": []}}


def test_complete_and_repeatable(bundle):
    mod, commit, spec = bundle
    rev = commit()
    first = mod.propose(rev, spec, ["unit"])
    assert set(first["paths"]) == {"base/item", "unit/LICENSE", "unit/sub/logic", "checks/test.py"}
    assert first == mod.propose(rev, spec, ["base", "unit"])
    Path("unit/sub/logic").write_text("dirty")
    assert mod.propose(rev, spec, ["unit"]) == first
    Path("config/split/candidate.json").write_text(json.dumps(first))
    Path("unit/sub/logic").write_text("unit/sub/logic")
    assert mod.propose(commit(), spec, ["unit"]) == first


@pytest.mark.parametrize("bad", ["missing", "unit/sub/logic", "../private", "unit/", "."])
def test_missing_or_invalid_root(bundle, bad):
    mod, commit, spec = bundle
    spec["base"]["roots"] = [bad]
    with pytest.raises(ValueError):
        mod.propose(commit(), spec, ["unit"])


def test_missing_dependency_and_link(bundle):
    mod, commit, spec = bundle
    rev = commit()
    with pytest.raises(ValueError):
        mod.propose(rev, {"unit": spec["unit"]}, ["unit"])
    Path("unit/link").symlink_to("../private/omit")
    with pytest.raises(ValueError):
        mod.propose(commit(), spec, ["unit"])


def test_changed_original_needs_new_decision(bundle):
    mod, commit, spec = bundle
    result = mod.propose(commit(), spec, ["unit"])
    Path("config/split/candidate.json").write_text(json.dumps(result))
    Path("unit/LICENSE").unlink()
    with pytest.raises(ValueError):
        mod.propose(commit(), spec, ["unit"])


def test_cycle_and_existing_example(bundle):
    mod, commit, spec = bundle
    spec["base"]["requires"].append("unit")
    result = mod.propose(commit(), spec, ["base"])
    assert "unit/LICENSE" in result["paths"]
    entry = result["paths"]["base/item"]
    entry["example"] = Path("base/item").read_text()
    entry["source"] = None
    Path("config/split/candidate.json").write_text(json.dumps(result))
    with pytest.raises(ValueError, match="substitution"):
        mod.propose(commit(), spec, ["base"])


def test_cli_refuses_overwrite(bundle, monkeypatch):
    import sys
    mod, commit, spec = bundle
    Path("spec.json").write_text(json.dumps(spec))
    monkeypatch.setattr(sys, "argv", ["propose", commit(), "spec.json", "proposal", "unit"])
    mod.main()
    before = Path("proposal").read_bytes()
    with pytest.raises(FileExistsError):
        mod.main()
    assert Path("proposal").read_bytes() == before


def test_report_all_stale_inputs_without_changing_reviewed_tree(bundle):
    mod, commit, spec = bundle
    plan = mod.propose(commit(), spec, ["unit"])
    path = Path("config/split/candidate.json")
    path.write_text(json.dumps(plan))
    before = path.read_bytes()
    Path("unit/LICENSE").unlink()
    Path("unit/sub/logic").write_text("new private text")
    Path("checks/test.py").write_text("also changed")
    Path("checks/test.py").chmod(0o755)
    revision = commit()
    with pytest.raises(ValueError) as error:
        mod.propose(revision, spec, ["base"])
    assert str(error.value).splitlines() == [
        "Prior inputs require review:",
        "content changed: 'checks/test.py'",
        "mode changed: 'checks/test.py'",
        "missing: 'unit/LICENSE'",
        "content changed: 'unit/sub/logic'",
    ]
    assert path.read_bytes() == before

def test_input_report_escapes_control_characters_and_rejects_bad_names(bundle):
    from transfer_packages import check_prior_inputs

    with pytest.raises(ValueError) as err:
        check_prior_inputs({"a": {"source": "a\n::warning::b"}}, {})
    assert len(str(err.value).splitlines()) == 2
    with pytest.raises(ValueError, match="invalid input name"):
        check_prior_inputs({"a": {"source": 7}}, {})
