"""Exercise the real runner entry point; no subprocess or /proc process is created."""
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

RUNNER = Path(os.environ.get("COMPANION_UPSTREAM_RUNNER", Path(__file__).with_name("run-upstream.py")))


class RunnerOutcomeTests(unittest.TestCase):
    def execute(self, state, suite_exit=0, same_identity=True, fixture_error=None):
        with tempfile.TemporaryDirectory(prefix="companion-runner-outcome-") as directory:
            root = Path(directory)
            source, evidence, sandbox = (root / name for name in ("source", "evidence", "sandbox"))
            (source / "tests").mkdir(parents=True)
            sandbox.mkdir()
            helper = source / "tests/hw-release-hold/with-case-timeout.mjs"
            helper.parent.mkdir()
            helper.write_bytes(Path(__file__).with_name("with-case-timeout.mjs").read_bytes())
            case = source / "tests/example.test.mjs"
            case.write_text('import test from "./hw-release-hold/with-case-timeout.mjs";\n')
            if fixture_error == "missing": helper.unlink()
            if fixture_error == "mismatch": helper.write_text("wrong helper")
            if fixture_error == "unbounded": case.write_text('import test from "node:test";\n')
            proc_stat = Path("/proc/987654321/stat")
            read_text = Path.read_text

            def read(path, *args, **kwargs):
                if path == proc_stat:
                    if state is None:
                        raise FileNotFoundError(path)
                    # Field22/starttime is index19 after the ')' terminator.
                    fields = [state] + ["0"] * 18 + ["123" if same_identity else "456"]
                    return "987654321 (owned fake) " + " ".join(fields)
                return read_text(path, *args, **kwargs)

            def run(command, **kwargs):
                journal = Path(kwargs["env"]["COMPANION_TEST_JOURNAL"])
                journal.write_text(json.dumps({"event": "fake-app-server-start", "pid": 987654321,
                                                "start_ticks": "123"}) + "\n")
                return SimpleNamespace(returncode=suite_exit)

            argv = [str(RUNNER), "--source", str(source), "--evidence", str(evidence)]
            errors = io.StringIO()
            with patch("sys.argv", argv), patch("subprocess.run", side_effect=run) as started, \
                    patch("tempfile.mkdtemp", return_value=str(sandbox)), \
                    patch.object(Path, "read_text", read), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
                with self.assertRaises(SystemExit) as stopped:
                    runpy.run_path(str(RUNNER), run_name="__main__")
            if fixture_error:
                self.assertEqual(started.call_count, 0)
                self.assertFalse((evidence / "upstream-receipt.json").exists())
                return stopped.exception.code, {"stderr": errors.getvalue()}
            self.assertEqual(started.call_count, 1)
            return stopped.exception.code, json.loads((evidence / "upstream-receipt.json").read_text())

    def test_case_deadline_is_not_a_cli_file_budget(self):
        _, receipt = self.execute(None)
        self.assertFalse(any(arg.startswith("--test-timeout") for arg in receipt["command"]))
        self.assertEqual(receipt["case_timeout_ms"], 30000)
        self.assertIsNone(receipt["file_timeout_ms"])
        self.assertTrue(receipt["requires_external_supervisor"])

    def test_missing_case_deadline_helper_refuses_before_execution(self):
        code, receipt = self.execute(None, fixture_error="missing")
        self.assertEqual(code, 2)
        self.assertIn("case deadline helper", receipt["stderr"])

    def test_changed_case_deadline_helper_refuses_before_execution(self):
        code, receipt = self.execute(None, fixture_error="mismatch")
        self.assertEqual(code, 2)
        self.assertIn("case deadline helper", receipt["stderr"])

    def test_unbounded_test_import_refuses_before_execution(self):
        code, receipt = self.execute(None, fixture_error="unbounded")
        self.assertEqual(code, 2)
        self.assertIn("unbounded test import", receipt["stderr"])

    def test_suite_success_with_owned_live_process_is_failure(self):
        code, receipt = self.execute("S")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["suite_exit"], 0)
        self.assertEqual(receipt["exit"], code)
        self.assertEqual(receipt["owned_remaining"][0]["state"], "S")

    def test_suite_success_with_owned_zombie_is_failure(self):
        code, receipt = self.execute("Z")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["owned_remaining"][0]["state"], "Z")

    def test_absent_owned_identity_allows_suite_success(self):
        code, receipt = self.execute(None)
        self.assertEqual(code, 0)
        self.assertEqual(receipt["owned_remaining"], [])

    def test_reused_pid_is_not_owned_and_allows_success(self):
        code, receipt = self.execute("S", same_identity=False)
        self.assertEqual(code, 0)
        self.assertEqual(receipt["owned_remaining"], [])

    def test_suite_failure_is_preserved_with_remaining_process(self):
        code, receipt = self.execute("S", suite_exit=7)
        self.assertEqual(code, 7)
        self.assertEqual(receipt["exit"], 7)

    def test_suite_failure_is_preserved_without_remaining_process(self):
        code, _ = self.execute(None, suite_exit=9)
        self.assertEqual(code, 9)


if __name__ == "__main__":
    unittest.main()
