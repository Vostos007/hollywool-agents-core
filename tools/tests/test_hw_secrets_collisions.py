"""Offline synthetic tests: no network, real identities, or real secret values."""
import contextlib
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location("collision_hw", Path(__file__).resolve().parents[1] / "hw_secrets.py")
hw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hw)
VALUE = "SYNTHETIC_COLLISION_VALUE"
OTHER = "SYNTHETIC_OTHER_VALUE"
TOKEN = "SYNTHETIC_SESSION_TOKEN"
MAP = {"domain": "https://synthetic.invalid", "projects": {"demo": {"id": "fake-id", "environments": ["dev", "prod"]}}}


def response(rows, rc=0):
    return subprocess.CompletedProcess([], rc, json.dumps(rows), VALUE)


class CollisionTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stdout, self.stderr = io.StringIO(), io.StringIO()
        self.stack.enter_context(contextlib.redirect_stdout(self.stdout))
        self.stack.enter_context(contextlib.redirect_stderr(self.stderr))
        self.stack.enter_context(mock.patch.dict(os.environ, {"INFISICAL_TOKEN": "old-token", "UNCHANGED": "ordinary"}, clear=True))
        self.stack.enter_context(mock.patch.object(hw, "load_map", return_value=MAP))
        self.identity = self.stack.enter_context(mock.patch.object(hw, "load_identity", return_value={}))
        self.login = self.stack.enter_context(mock.patch.object(hw, "login", return_value=TOKEN))
        self.cli = self.stack.enter_context(mock.patch.object(hw.subprocess, "run", return_value=response([{"key": "KEY", "value": VALUE}])))
        self.exec = self.stack.enter_context(mock.patch.object(hw.os, "execvpe"))
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.out = self.tmp / "service.env"

    def tearDown(self):
        output = self.stdout.getvalue() + self.stderr.getvalue()
        for planted in (VALUE, OTHER, TOKEN):
            self.assertNotIn(planted, output)

    def run_command(self, *flags, env="dev"):
        hw.cmd_run(["--project", "demo", "--env", env, *flags, "--", "synthetic-command"])

    def export_command(self, *flags, env="dev"):
        hw.cmd_export_envfile(["--project", "demo", "--env", env, *flags, "--out", str(self.out)])

    def fails(self, action, code=75):
        self.stdout.seek(0); self.stdout.truncate()
        self.stderr.seek(0); self.stderr.truncate()
        with self.assertRaises(SystemExit) as caught:
            action()
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.stdout.getvalue(), "")
        if code == 75:
            self.assertEqual(self.stderr.getvalue(), "export invalid\n")
        self.exec.assert_not_called()

    def test_strict_rejects_all_duplicate_orders_even_equal_values(self):
        for second in (VALUE, OTHER):
            for rows in itertools.permutations([{"key": "DUP", "value": VALUE}, {"key": "DUP", "value": second}, {"key": "UNIQUE", "value": VALUE}]):
                self.cli.return_value = response(rows)
                self.fails(lambda: self.run_command("--strict"))

    def test_legacy_first_wins_and_flat_union_preserved(self):
        for first, second in ((VALUE, OTHER), (OTHER, VALUE)):
            self.cli.return_value = response([{"key": "DUP", "value": first}, {"key": "UNIQUE", "value": OTHER}, {"key": "DUP", "value": second}])
            self.run_command()
            child = self.exec.call_args.args[2]
            self.assertEqual(child["DUP"], first)
            self.assertEqual(child["UNIQUE"], OTHER)
            self.assertIn("--recursive", self.cli.call_args.args[0])

    def test_unique_strict_export_order_independent(self):
        for rows in itertools.permutations([{"key": "A", "value": VALUE}, {"key": "B", "value": OTHER}]):
            self.cli.return_value = response(rows)
            self.export_command("--strict")
            self.assertEqual(self.out.read_text(), "A=" + VALUE + "\nB=" + OTHER + "\n")
            self.assertEqual(self.out.stat().st_mode & 0o777, 0o600)

    def test_direct_exact_flags_and_explicit_root(self):
        self.run_command("--direct", "--path", "/")
        args = self.cli.call_args.args[0]
        self.assertEqual(args, ["infisical", "secrets", "--domain", MAP["domain"], "--projectId", "fake-id", "--env", "dev", "--path", "/", "--recursive=false", "--include-imports=false", "--secret-overriding=false", "-o", "json", "--silent", "--expand=false"])
        self.assertNotIn(TOKEN, args)
        self.assertEqual(self.cli.call_args.kwargs["env"]["INFISICAL_TOKEN"], TOKEN)
        child = self.exec.call_args.args[2]
        self.assertNotIn("INFISICAL_TOKEN", child)
        self.assertEqual(child["UNCHANGED"], "ordinary")
        self.assertEqual(child["KEY"], VALUE)

    def test_direct_does_not_read_other_folders(self):
        self.export_command("--direct", "--path", "/shopware-core/")
        self.cli.assert_called_once()
        args = self.cli.call_args.args[0]
        self.assertEqual(args[args.index("--path") + 1], "/shopware-core")

    def test_direct_implies_strict_for_both_commands(self):
        self.cli.return_value = response([{"key": "DUP", "value": VALUE}, {"key": "DUP", "value": VALUE}])
        for command in (self.run_command, self.export_command):
            self.fails(lambda: command("--direct", "--path", "/"))
            self.assertFalse(self.out.exists())

    def test_direct_requires_path_before_credentials_or_cli(self):
        for command in (self.run_command, self.export_command):
            for flags in (("--direct",), ("--direct", "--path", ""), ("--direct", "--path", "relative"), ("--direct", "--path", "/a/../b"), ("--direct", "--path", "//"), ("--direct", "--path", "/a\nb")):
                self.fails(lambda: command(*flags), 64)
        self.identity.assert_not_called(); self.login.assert_not_called(); self.cli.assert_not_called()

    def test_direct_and_no_recursive_are_consistent(self):
        self.run_command("--direct", "--no-recursive", "--strict", "--path", "/")
        self.assertIn("--recursive=false", self.cli.call_args.args[0])

    def test_legacy_nonrecursive_command_unchanged(self):
        self.run_command("--no-recursive", "--path", "/")
        args = self.cli.call_args.args[0]
        self.assertEqual(args[:2], ["infisical", "export"])
        self.assertIn("--format", args)
        self.assertNotIn("--recursive=false", args)

    def test_no_hidden_environment_enables_new_modes(self):
        os.environ.update({"HW_SECRETS_STRICT": "1", "HW_SECRETS_DIRECT": "1", "HW_SECRETS_PATH": "/other"})
        self.cli.return_value = response([{"key": "DUP", "value": VALUE}, {"key": "DUP", "value": OTHER}])
        self.run_command()
        self.assertEqual(self.exec.call_args.args[2]["DUP"], VALUE)
        self.assertNotIn("--path", self.cli.call_args.args[0])

    def test_inherited_variable_is_overwritten_only_if_selected_key_exists(self):
        os.environ["KEY"] = OTHER
        self.run_command("--direct", "--path", "/")
        self.assertEqual(self.exec.call_args.args[2]["KEY"], VALUE)

    def test_missing_selected_key_retains_inherited_variable(self):
        os.environ["PARENT_ONLY"] = OTHER
        self.run_command("--direct", "--path", "/")
        self.assertEqual(self.exec.call_args.args[2]["PARENT_ONLY"], OTHER)
        self.export_command("--direct", "--path", "/")
        self.assertNotIn("PARENT_ONLY", self.out.read_text())

    def test_mixed_cli_key_schemas_detect_duplicate(self):
        self.cli.return_value = response([{"key": "DUP", "value": VALUE}, {"secretKey": "DUP", "secretValue": OTHER}])
        self.fails(lambda: self.run_command("--strict"))

    def test_strict_failure_preserves_previous_envfile(self):
        self.out.write_text("old-projection\n"); self.out.chmod(0o600)
        inode = self.out.stat().st_ino
        self.cli.return_value = response([{"key": "DUP", "value": VALUE}, {"key": "DUP", "value": OTHER}])
        self.fails(lambda: self.export_command("--strict"))
        self.assertEqual(self.out.read_text(), "old-projection\n")
        self.assertEqual(self.out.stat().st_ino, inode)
        self.assertFalse(Path(str(self.out) + ".tmp").exists())

    def test_bad_cli_status_and_json_never_launch_or_replace(self):
        for result in (response([{"key": "KEY", "value": VALUE}], 1), response([None]), response([VALUE]), response({"value": VALUE}), response(None), response([]), subprocess.CompletedProcess([], 0, VALUE + "malformed", TOKEN)):
            self.cli.return_value = result
            for command in (self.run_command, self.export_command):
                self.fails(lambda: command("--direct", "--path", "/"))
                self.assertFalse(self.out.exists())

    def test_invalid_response_preserves_existing_projection(self):
        self.out.write_text("old-projection\n"); self.out.chmod(0o600)
        inode = self.out.stat().st_ino
        for result in (response([{"key": "KEY", "value": VALUE}], 1), response([None]), response(None), response([]), subprocess.CompletedProcess([], 0, VALUE, TOKEN)):
            self.cli.return_value = result
            self.fails(lambda: self.export_command("--direct", "--path", "/"))
            self.assertEqual(self.out.read_text(), "old-projection\n")
            self.assertEqual(self.out.stat().st_ino, inode)
            self.assertFalse(Path(str(self.out) + ".tmp").exists())

    def test_direct_selects_requested_folder_without_precedence_guess(self):
        values = {"/": VALUE, "/sub": OTHER}
        def cli(args, **kwargs):
            path = args[args.index("--path") + 1]
            return response([{"secretKey": "DUP", "secretValue": values[path]}])
        self.cli.side_effect = cli
        for folder in ("/sub", "/", "/sub"):
            self.run_command("--direct", "--path", folder)
            self.assertEqual(self.exec.call_args.args[2]["DUP"], values[folder])

    def test_subprocess_errors_redacted(self):
        for error in (OSError(VALUE), subprocess.TimeoutExpired(TOKEN, 30, output=VALUE, stderr=OTHER)):
            self.cli.side_effect = error
            self.fails(lambda: self.run_command("--strict"))

    def test_strict_bad_keys_and_values(self):
        for row in ({"key": "A", "secretKey": "B", "value": VALUE}, {"key": "A\nB", "value": VALUE}, {"key": "A=B", "value": VALUE}, {"key": "A", "value": "\0"}, {"key": "A", "value": 3}):
            self.cli.return_value = response([row])
            self.fails(lambda: self.run_command("--strict"))

    def test_prod_gate_before_login_for_both_modes_and_commands(self):
        for command in (self.run_command, self.export_command):
            for flags in (("--strict",), ("--direct", "--path", "/")):
                self.fails(lambda: command(*flags, env="prod"), 77)
        self.identity.assert_not_called(); self.login.assert_not_called(); self.cli.assert_not_called()

    def test_explicit_prod_permission_preserved(self):
        os.environ["HW_SECRETS_ALLOW_PROD"] = "1"
        self.run_command("--direct", "--path", "/", env="prod")
        self.exec.assert_called_once()

    def test_login_failure_stops_before_export(self):
        self.login.side_effect = lambda *args: hw.die(76, "hw-secrets: login failed (HTTP 500)")
        self.fails(lambda: self.run_command("--direct", "--path", "/"), 76)
        self.cli.assert_not_called()


if __name__ == "__main__":
    unittest.main()
