"""Run the exported workflow's actual test command against isolated Git trees."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "public/workflows/preview.yml"
if not WORKFLOW.exists():
    WORKFLOW = ROOT / ".github/workflows/preview.yml"
DOCUMENT = yaml.safe_load(WORKFLOW.read_text())
JOB = DOCUMENT["jobs"]["preview-result"]


def test_preview_is_read_only_and_hosted():
    assert DOCUMENT["permissions"] == {"contents": "read"}
    assert list(DOCUMENT["jobs"]) == ["preview-result"]
    assert JOB["runs-on"] == "ubuntu-24.04"
    assert JOB["steps"][0]["with"]["persist-credentials"] is False
    assert "github.event_name" in DOCUMENT["concurrency"]["group"]
    assert set(DOCUMENT[True]) == {"push", "pull_request", "schedule"}
    assert not re.search(r"secrets|github[.\[]+['\"]?token", WORKFLOW.read_text(), re.IGNORECASE)
    assert all("${{" not in step.get("run", "") for step in JOB["steps"])
    for step in JOB["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}", step["uses"])


@pytest.mark.parametrize(("body", "ok"), [
    (None, False),
    ("deselect", False),
    ("def test_ok(): pass", True),
    ("def test_bad(): assert False", False),
    ("import pytest\npytest.skip('skip', allow_module_level=True)", False),
    ("import pytest\n@pytest.mark.skip(reason='skip')\ndef test_skip(): pass", False),
    ("import pytest\n@pytest.mark.xfail\ndef test_expected(): assert False", False),
    ("import pytest\n@pytest.mark.xfail\ndef test_unexpected(): pass", False),
    ("def test_broken(:", False),
])
def test_exported_command(tmp_path, body, ok):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    if body == "deselect":
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -k also_runs\n")
        body = "def test_excluded(): pass"
    if body is not None:
        (tmp_path / "test_sample.py").write_text(body)
        (tmp_path / "other_test.py").write_text("def test_also_runs(): pass")
        subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    env = {"PATH": f"{Path(sys.executable).parent}:{os.defpath}", "HOME": str(tmp_path), "PYTHONPATH": os.pathsep.join(sys.path),
           "RUNNER_TEMP": str(tmp_path), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    result = subprocess.run(["bash", "-c", JOB["steps"][-1]["run"]], env=env, cwd=tmp_path,
                            capture_output=True, text=True, check=False)
    assert result.returncode in (0, 1, 2), result.stderr
    assert (result.returncode == 0) == ok, result.stdout + result.stderr
    if ok:
        assert "2 passed" in result.stdout
        assert result.stdout.count("CASE ") == 2

@pytest.mark.parametrize("duplicate", [True, False])
def test_nightly_scope(tmp_path, duplicate):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    tests = tmp_path / "tools/memory/tests"
    tests.mkdir(parents=True)
    for name in ("test_memclean", "test_obsarchive"):
        (tests / (name + ".py")).write_text("def test_ok(): pass")
    (tmp_path / "test_other.py").write_text("def test_unrelated(): assert False")
    if duplicate:
        (tmp_path / "conftest.py").write_text("def pytest_collection_modifyitems(items): items.append(items[0])")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    env = {"PATH": f"{Path(sys.executable).parent}:{os.defpath}", "HOME": str(tmp_path),
           "PYTHONPATH": os.pathsep.join(sys.path), "GITHUB_EVENT_NAME": "schedule",
           "RUNNER_TEMP": str(tmp_path), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    result = subprocess.run(["bash", "-c", JOB["steps"][-1]["run"]], env=env, cwd=tmp_path,
                            capture_output=True, text=True, check=False)
    assert result.returncode == int(duplicate), result.stdout + result.stderr
    assert ("Duplicate test" in result.stdout + result.stderr) == duplicate
    assert result.stdout.count("CASE ") == 2
