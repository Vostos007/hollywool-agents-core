"""Run the exported matrix workflow's shard, aggregator, and schedule commands against isolated Git trees."""
import json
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
SHARD_JOB = DOCUMENT["jobs"]["shard"]
RESULT_JOB = DOCUMENT["jobs"]["preview-result"]


def _step_run(job, name):
    for step in job["steps"]:
        if step.get("name") == name:
            return step["run"]
    raise KeyError(name)


SHARD_RUN = _step_run(SHARD_JOB, "Test exported Python shard")
VERIFY_RUN = _step_run(RESULT_JOB, "Verify matrix shards")
SCHEDULE_RUN = _step_run(RESULT_JOB, "Test every exported Python suite")


def _clean_env(tmp_path, extra=None):
    pypath = os.pathsep.join(
        dict.fromkeys(
            p for p in sys.path if p and not p.startswith(("/tmp", str(tmp_path.parent)))
        )
    )
    env = {
        "PATH": f"{Path(sys.executable).parent}:{os.defpath}",
        "HOME": str(tmp_path),
        "PYTHONPATH": pypath,
        "RUNNER_TEMP": str(tmp_path),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "GITHUB_SHA": "a" * 40,
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    if extra:
        env.update(extra)
    return env


def test_preview_is_read_only_and_hosted():
    assert DOCUMENT["permissions"] == {"contents": "read"}
    assert list(DOCUMENT["jobs"]) == ["shard", "preview-result"]
    assert SHARD_JOB["if"] == "github.event_name != 'schedule'"
    assert SHARD_JOB["strategy"]["fail-fast"] is False
    assert SHARD_JOB["strategy"]["matrix"]["shard"] == [0, 1, 2, 3, 4, 5]
    assert RESULT_JOB["needs"] == ["shard"]
    assert RESULT_JOB["if"] == "always()"
    for job in (SHARD_JOB, RESULT_JOB):
        assert job["runs-on"] == "ubuntu-24.04"
        assert job["steps"][0]["with"]["persist-credentials"] is False
        assert all("${{" not in step.get("run", "") for step in job["steps"])
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}", step["uses"])
    assert "github.event_name" in DOCUMENT["concurrency"]["group"]
    assert set(DOCUMENT[True]) == {"push", "pull_request", "schedule"}
    assert not re.search(
        r"secrets|github[.\[]+['\"]?token", WORKFLOW.read_text(), re.IGNORECASE
    )


@pytest.mark.parametrize(("body", "ok"), [
    (None, False),
    ("deselect", False),
    ("def test_ok(): pass", True),
    ("def test_bad(): assert False", False),
    ("import pytest\npytest.skip('skip', allow_module_level=True)", False),
    ("import pytest\n@pytest.mark.skip(reason='skip')\ndef test_skip(): pass", False),
    ("import pytest\n@pytest.mark.xfail\ndef test_expected(): assert False", False),
    ("import pytest\n@pytest.mark.xfail\ndef test_unexpected(): pass", False),
    ("import os\nos._exit(0)", False),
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
    report = tmp_path / "shard-0.json"
    env = _clean_env(tmp_path, {"SHARD_INDEX": "0", "SHARD_TOTAL": "1", "REPORT_PATH": str(report)})
    result = subprocess.run(["bash", "-c", SHARD_RUN], env=env, cwd=tmp_path,
                            capture_output=True, text=True, check=False)
    assert result.returncode in (0, 1, 2), result.stderr
    assert (result.returncode == 0) == ok, result.stdout + result.stderr
    if ok:
        assert "2 passed" in result.stdout
        assert result.stdout.count("CASE ") == 2
        data = json.loads(report.read_text(encoding="utf-8"))
        assert len(data["cases"]) == 2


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
    env = _clean_env(tmp_path, {"GITHUB_EVENT_NAME": "schedule"})
    result = subprocess.run(["bash", "-c", SCHEDULE_RUN], env=env, cwd=tmp_path,
                            capture_output=True, text=True, check=False)
    assert result.returncode == int(duplicate), result.stdout + result.stderr
    assert ("Duplicate test" in result.stdout + result.stderr) == duplicate
    assert result.stdout.count("CASE ") == 2


@pytest.mark.parametrize(("mode", "ok", "needle"), [
    ("ok", True, "TOTAL_UNIQUE_CASES=10"),
    ("unicode_sep", True, "TOTAL_UNIQUE_CASES=10"),
    ("missing_report", False, "Missing shard report"),
    ("bad_sha", False, "identity mismatch"),
    ("bad_attempt", False, "identity mismatch"),
    ("partial_rerun", True, "TOTAL_UNIQUE_CASES=10"),
    ("rerun_wrong_run", False, "identity mismatch"),
    ("rerun_zero", False, "identity mismatch"),
    ("rerun_wrong_sha", False, "identity mismatch"),
    ("bad_duration", False, "Invalid duration_s"),
    ("bad_suite_list", False, "suite mismatch"),
    ("zero_case_suite", False, "zero executed cases"),
    ("shard_failed", False, "Shard job did not succeed"),
    ("cross_shard_dup", False, "Duplicate test across shards"),
])
def test_matrix_shards_and_aggregator_verify_reports_and_nodeids(tmp_path, mode, ok, needle):
    repo = tmp_path / "repo"
    repo.mkdir()
    shards_dir = tmp_path / "shards"
    shards_dir.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    for i in range(10):
        name = f"test_shard_{i:02d}.py"
        if mode == "unicode_sep" and i in (1, 2):
            name = f"test_u\u2028{i}.py"
        body = "X = 1\n" if (mode == "zero_case_suite" and i == 4) else f"def test_ok_{i}(): pass\n"
        (repo / name).write_text(body, encoding="utf-8")
    # Non-test selector module matching test_*.py must be excluded from both shard and aggregator.
    (repo / "tools").mkdir(exist_ok=True)
    (repo / "tools" / "test_select.py").write_text("SELECTOR = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)

    for idx in range(4):
        report = shards_dir / f"shard-{idx}.json"
        env = _clean_env(tmp_path, {"SHARD_INDEX": str(idx), "SHARD_TOTAL": "4", "REPORT_PATH": str(report)})
        res = subprocess.run(["bash", "-c", SHARD_RUN], env=env, cwd=repo,
                             capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stdout + res.stderr

    if mode == "missing_report":
        (shards_dir / "shard-2.json").unlink()
    elif mode == "bad_sha":
        p = shards_dir / "shard-1.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        d["sha"] = "f" * 40
        p.write_text(json.dumps(d), encoding="utf-8")
    elif mode == "bad_attempt":
        p = shards_dir / "shard-1.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        d["run_attempt"] = "2"
        p.write_text(json.dumps(d), encoding="utf-8")
    elif mode == "bad_duration":
        p = shards_dir / "shard-1.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        d["duration_s"] = "not-a-number"
        p.write_text(json.dumps(d), encoding="utf-8")
    elif mode == "bad_suite_list":
        p = shards_dir / "shard-0.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        d["suites"] = d["suites"][:-1]
        p.write_text(json.dumps(d), encoding="utf-8")
    elif mode == "cross_shard_dup":
        p0 = shards_dir / "shard-0.json"
        p1 = shards_dir / "shard-1.json"
        d0 = json.loads(p0.read_text(encoding="utf-8"))
        d1 = json.loads(p1.read_text(encoding="utf-8"))
        d1["cases"].append(d0["cases"][0])
        p1.write_text(json.dumps(d1), encoding="utf-8")

    verify_env = _clean_env(tmp_path, {
        "SHARD_RESULT": "cancelled" if mode == "shard_failed" else "success",
        "SHARD_TOTAL": "4",
        "SHARDS_DIR": str(shards_dir),
    })
    if mode.startswith("rerun_") or mode == "partial_rerun":
        verify_env["GITHUB_RUN_ATTEMPT"] = "2"
        # Only one shard ran again. Its newer report replaces that shard alone.
        newest = shards_dir / "shard-2.json"
        updated = json.loads(newest.read_text())
        updated["run_attempt"] = "2"
        newest.write_text(json.dumps(updated))
        if mode.startswith("rerun_"):
            previous = shards_dir / "shard-0.json"
            data = json.loads(previous.read_text())
            data.update({"rerun_wrong_run": {"run_id": "5678"},
                         "rerun_zero": {"run_attempt": "0"},
                         "rerun_wrong_sha": {"sha": "c" * 40}}[mode])
            previous.write_text(json.dumps(data))
    for report in shards_dir.glob("shard-*.json"):
        folder = shards_dir / ("preview-" + report.stem)
        folder.mkdir()
        report.rename(folder / report.name)
    agg = subprocess.run(["bash", "-c", VERIFY_RUN], env=verify_env, cwd=repo,
                         capture_output=True, text=True, check=False)
    assert (agg.returncode == 0) == ok, agg.stdout + agg.stderr
    if needle:
        assert needle in agg.stdout + agg.stderr


@pytest.mark.parametrize("mode", [0o500, 0o400, 0o000])
def test_shard_cleanup_handles_unreadable_dirs_without_following_symlinks(tmp_path, mode):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "keep.txt"
    victim.write_text("safe", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "test_perm.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "def test_makes_locked_dir():\n"
        "    root = Path(os.environ['TMPDIR']) / 'locked'\n"
        "    child = root / 'sub'\n"
        "    child.mkdir(parents=True)\n"
        "    (child / 'f').write_text('x')\n"
        f"    (root / 'link').symlink_to({str(outside)!r})\n"
        f"    child.chmod({mode:#o})\n"
        f"    root.chmod({mode:#o})\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    report = tmp_path / "shard-0.json"
    env = _clean_env(tmp_path, {"SHARD_INDEX": "0", "SHARD_TOTAL": "1", "REPORT_PATH": str(report)})
    result = subprocess.run(["bash", "-c", SHARD_RUN], env=env, cwd=repo,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert victim.read_text(encoding="utf-8") == "safe"


def test_retry_replaces_only_the_rerun_shard_in_the_same_run():
    upload, = [step["with"] for step in SHARD_JOB["steps"]
               if step.get("uses", "").startswith("actions/upload-artifact@")]
    download, = [step["with"] for step in RESULT_JOB["steps"]
                 if step.get("uses", "").startswith("actions/download-artifact@")]
    assert upload["name"] == "preview-shard-" + "${{ matrix.shard }}"
    assert upload["overwrite"] is True
    assert upload["if-no-files-found"] == "error"
    assert download["pattern"] == "preview-shard-*"
    assert download["merge-multiple"] is False
    assert "run-id" not in download
