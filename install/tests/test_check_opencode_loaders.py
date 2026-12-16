import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

SPEC = importlib.util.spec_from_file_location(
    "check_opencode_loaders", Path(__file__).resolve().parents[1] / "check_opencode_loaders.py")
loaders = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(loaders)


@pytest.fixture
def probe_cli(tmp_path, monkeypatch):
    adapter = tmp_path / "AGENTS.md"
    adapter.write_text("# Probe fixture\n")
    output = tmp_path / "result"
    monkeypatch.setattr(sys, "argv", ["check_opencode_loaders.py", "--adapter", str(adapter),
                                     "--output", str(output), "--opencode", "/usr/bin/true",
                                     "--opencode2", "/usr/bin/true", "--timeout", "1"])
    return output


@pytest.mark.parametrize("failure", ["timeout", "empty", "invalid"])
def test_outer_failure_writes_result(probe_cli, monkeypatch, capsys, failure):
    def run(command, *, capture_output, timeout):
        assert timeout == 36 and capture_output
        assert "--unshare-net" in command and "--clearenv" in command
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, 0, b"not json" if failure == "invalid" else b"", b"")

    monkeypatch.setattr(loaders.subprocess, "run", run)
    assert loaders.main() != 0
    report = json.loads((probe_cli / "result.json").read_text())
    assert ("36" if failure == "timeout" else "JSON") in report["error"]
    assert report == json.loads(capsys.readouterr().out)
    assert list(probe_cli.iterdir()) == [probe_cli / "result.json"]


def test_npm_launcher_is_diagnosed_before_sandbox(probe_cli, tmp_path, monkeypatch):
    launcher = tmp_path / "opencode-npm"
    launcher.write_text("#!/usr/bin/env node\nrequire('opencode-ai');\n")
    launcher.chmod(0o700)
    sys.argv[sys.argv.index("--opencode") + 1] = str(launcher)
    monkeypatch.setattr(loaders.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected launch"))
    assert loaders.main() != 0
    report = json.loads((probe_cli / "result.json").read_text())
    assert all(word in report["error"] for word in ("opencode", "npm", "node_modules"))


def test_inner_timeout_names_client_and_case(tmp_path, monkeypatch, capsys):
    source = tmp_path / "AGENTS.md"
    source.write_text("# Probe fixture\n")
    monkeypatch.setattr(loaders, "Path", lambda path: source if path == "/source/AGENTS.md" else Path(path))
    monkeypatch.setattr(loaders.subprocess, "check_output", lambda *a, **kw: "test-version\n")

    def run_case(executable, positive, adapter, timeout):
        if executable.endswith("opencode") and positive:
            raise subprocess.TimeoutExpired(executable, timeout)
        return {"linked": positive, "primary_request_counts": [int(positive)], "passed": True}

    monkeypatch.setattr(loaders, "run_case", run_case)
    assert loaders.probe(1) == 1
    report = json.loads(capsys.readouterr().out)
    failed, negative = report["opencode"]["cases"]
    assert failed["linked"] and not failed["passed"] and "1" in failed["error"]
    assert negative["passed"] and all(case["passed"] for case in report["opencode2"]["cases"])
