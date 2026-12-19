"""Offline stdlib regression tests: synthetic data, no CLI/network/identity files.

Run: python -m unittest discover -s tools/tests -p test_hw_secrets_inventory.py -v
The repository's existing pytest suite should also run in CI before merging.
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock


SOURCE = Path(__file__).resolve().parents[1] / "hw_secrets.py"
SPEC = importlib.util.spec_from_file_location("inventory_test_hw_secrets", SOURCE)
hw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hw)

VALUE = "SYNTHETIC_VALUE_MUST_NEVER_APPEAR"
TOKEN = "SYNTHETIC_TOKEN_MUST_NEVER_APPEAR"
MAP = {"domain": "https://synthetic.invalid", "projects": {
    "demo": {"id": "synthetic-project", "environments": ["dev", "prod"], "folders": ["/"]}}}


def response(rows, rc=0):
    return subprocess.CompletedProcess([], rc, json.dumps(rows), VALUE)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(self.stdout))
        self.stack.enter_context(contextlib.redirect_stderr(self.stderr))
        self.stack.enter_context(mock.patch.dict(os.environ, {}, clear=True))
        self.stack.enter_context(mock.patch.object(hw, "load_map", return_value=MAP))
        self.identity = self.stack.enter_context(mock.patch.object(hw, "load_identity", return_value={}))
        self.login = self.stack.enter_context(mock.patch.object(hw, "login", return_value=TOKEN))
        self.run = self.stack.enter_context(mock.patch.object(hw.subprocess, "run"))

    def tearDown(self):
        for marker in (VALUE, TOKEN):
            self.assertNotIn(marker, self.stdout.getvalue() + self.stderr.getvalue())

    def cli_tree(self, keys=None, folders=None):
        keys, folders = keys or {}, folders or {}

        def run(args, **kwargs):
            path = args[args.index("--path") + 1]
            if args[:4] == ["infisical", "secrets", "folders", "get"]:
                return response([{"folderName": name, "folderPath": path, "folderId": "synthetic-id"}
                                 for name in folders.get(path, [])])
            return response([{"secretKey": key, "secretValue": VALUE} for key in keys.get(path, [])])

        self.run.side_effect = run

    def names(self, *extra):
        hw.cmd_names(["--project", "demo", "--env", "dev", "--inventory", *extra])

    def invalid(self, code=75, message="inventory invalid", action=None):
        with self.assertRaises(SystemExit) as caught:
            (action or self.names)()
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertEqual(self.stderr.getvalue().strip(), message)

    def test_nested_paths_duplicates_and_deterministic_order(self):
        self.cli_tree({"/": ["ROOT"], "/a": ["SAME", "A"], "/b": ["SAME"], "/a/deep": ["DEEP"]},
                      {"/": ["b", "a"], "/a": ["deep"]})
        self.names()
        self.assertEqual(self.stdout.getvalue().splitlines(),
                         ["/\tROOT", "/a\tA", "/a\tSAME", "/a/deep\tDEEP", "/b\tSAME"])
        self.assertEqual(self.stderr.getvalue().strip(),
                         "hw-secrets: duplicate key names across folders: 1 (values not compared)")
        self.assertEqual(self.run.call_count, 8)

    def test_path_scope_and_trailing_slash(self):
        self.cli_tree({"/sub": ["KEY"], "/sub/deep": ["CHILD"]}, {"/sub": ["deep"]})
        self.names("--path", "/sub/")
        self.assertEqual(self.stdout.getvalue().splitlines(), ["/sub\tKEY", "/sub/deep\tCHILD"])
        self.assertTrue(all(c.args[0][c.args[0].index("--path") + 1].startswith("/sub")
                            for c in self.run.call_args_list))

    def test_empty_root_still_visits_children(self):
        self.cli_tree({"/child": ["KEY"]}, {"/": ["child"]})
        self.names()
        self.assertEqual(self.stdout.getvalue(), "/child\tKEY\n")

    def test_empty_cli_null_is_success(self):
        self.run.return_value = response(None)
        self.names()
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertEqual(self.run.call_count, 2)

    def test_command_flags_token_transport_and_no_recursive_export(self):
        self.cli_tree({"/": ["KEY"]})
        self.names()
        secret_call, folder_call = self.run.call_args_list
        args = secret_call.args[0]
        for flag in ["--recursive=false", "--include-imports=false", "--secret-overriding=false", "--expand=false"]:
            self.assertIn(flag, args)
        self.assertEqual(folder_call.args[0][:4], ["infisical", "secrets", "folders", "get"])
        for call in self.run.call_args_list:
            self.assertNotIn(TOKEN, call.args[0])
            self.assertEqual(call.kwargs["env"]["INFISICAL_TOKEN"], TOKEN)
            self.assertTrue(call.kwargs["capture_output"])
            self.assertEqual(call.kwargs["timeout"], 30)

    def test_key_value_and_secret_key_schema_supported(self):
        self.run.side_effect = [response([{"key": "LEGACY", "value": VALUE}, {"secretKey": "MODERN"}]), response([])]
        self.names()
        self.assertEqual(self.stdout.getvalue().splitlines(), ["/\tLEGACY", "/\tMODERN"])

    def test_same_name_in_same_folder_is_ambiguous(self):
        self.cli_tree({"/": ["DUP", "DUP"]})
        self.invalid()

    def test_late_folder_failure_has_no_partial_stdout(self):
        self.run.side_effect = [response([{"secretKey": "ROOT", "secretValue": VALUE}]),
                               response([{"folderName": "child", "folderPath": "/"}]),
                               response([{"secretKey": "CHILD"}], rc=1)]
        self.invalid()

    def test_nonzero_exit_even_with_valid_json_is_rejected(self):
        self.run.return_value = response([{"secretKey": "KEY", "secretValue": VALUE}], rc=1)
        self.invalid()

    def test_malformed_json_is_redacted(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, VALUE + "{", VALUE)
        self.invalid()

    def test_response_shapes_fail_closed(self):
        for rows in [{"error": VALUE}, [VALUE], [None], [1]]:
            with self.subTest(rows_type=type(rows).__name__):
                self.stderr.seek(0); self.stderr.truncate(0)
                self.run.return_value = response(rows)
                self.invalid()

    def test_invalid_key_metadata_fails_closed(self):
        for row in [{}, {"secretKey": None}, {"secretKey": ""}, {"secretKey": "X\nY"},
                    {"secretKey": "X\tY"}, {"secretKey": "X\x1bY"}, {"secretKey": "X=Y"},
                    {"key": "ONE", "secretKey": "OTHER"}]:
            with self.subTest(row_keys=list(row)):
                self.stderr.seek(0); self.stderr.truncate(0)
                self.run.return_value = response([row])
                self.invalid()

    def test_existing_nonstandard_printable_key_is_reported(self):
        self.cli_tree({"/": ["Yandex Direct API ( SalesNinja)"]})
        self.names()
        self.assertEqual(self.stdout.getvalue(), "/\tYandex Direct API ( SalesNinja)\n")

    def test_invalid_folder_metadata_fails_closed(self):
        for child in [{}, {"folderName": ".", "folderPath": "/"}, {"folderName": "..", "folderPath": "/"},
                      {"folderName": "a/b", "folderPath": "/"}, {"folderName": "a\nb", "folderPath": "/"},
                      {"folderName": "", "folderPath": "/"}, {"folderName": "child", "folderPath": "/wrong"}]:
            with self.subTest(child_keys=list(child)):
                self.stderr.seek(0); self.stderr.truncate(0)
                self.run.side_effect = [response([]), response([child])]
                self.invalid()

    def test_duplicate_child_folder_rejected(self):
        self.cli_tree(folders={"/": ["a", "a"]})
        self.invalid()

    def test_invalid_input_paths_fail_before_cli(self):
        for path in ["relative", "/a/../b", "/a/./b", "//a", "/a\nb"]:
            with self.subTest(path=repr(path)):
                self.stderr.seek(0); self.stderr.truncate(0)
                self.invalid(64, "hw-secrets: invalid inventory path", lambda: self.names("--path", path))
        self.run.assert_not_called()

    def test_folder_limit_prevents_unbounded_traversal(self):
        self.cli_tree(folders={"/": ["a", "b"]})
        self.invalid(action=lambda: hw.inventory_names("domain", TOKEN, "project", "dev", max_folders=2))
        self.assertEqual(self.run.call_count, 2)

    def test_subprocess_errors_do_not_echo_payloads(self):
        errors = [OSError(VALUE), subprocess.TimeoutExpired(["infisical"], 30, output=VALUE, stderr=VALUE),
                  subprocess.CalledProcessError(1, ["infisical"], output=VALUE, stderr=VALUE)]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.stderr.seek(0); self.stderr.truncate(0)
                self.run.side_effect = error
                self.invalid()

    def test_prod_gate_is_preserved_before_login(self):
        self.invalid(77, "hw-secrets: prod requires HW_SECRETS_ALLOW_PROD=1",
                     lambda: hw.cmd_names(["--project", "demo", "--env", "prod", "--inventory"]))
        self.login.assert_not_called()
        self.identity.assert_not_called()
        self.run.assert_not_called()

    def test_explicit_prod_gate_uses_requested_env(self):
        os.environ["HW_SECRETS_ALLOW_PROD"] = "1"
        self.cli_tree({"/": ["KEY"]})
        hw.cmd_names(["--project", "demo", "--env", "prod", "--inventory"])
        for call in self.run.call_args_list:
            args = call.args[0]
            self.assertEqual(args[args.index("--env") + 1], "prod")

    def test_default_names_preserves_existing_union_output(self):
        self.run.return_value = response([{"key": "B", "value": VALUE}, {"key": "A", "value": VALUE},
                                          {"key": "A", "value": "different-synthetic-value"}])
        hw.cmd_names(["--project", "demo", "--env", "dev", "--path", "/scope"])
        self.assertEqual(self.stdout.getvalue().splitlines(), ["/scope\tA", "/scope\tB"])
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertEqual(self.run.call_count, 1)
        self.assertIn("--recursive", self.run.call_args.args[0])

    def test_run_export_keeps_first_value_for_duplicate_names(self):
        self.run.return_value = response([{"key": "KEY", "value": "first-synthetic"},
                                          {"key": "KEY", "value": "second-synthetic"}])
        self.assertEqual(hw.export_secrets("domain", TOKEN, "project", "dev", None, True),
                         {"KEY": "first-synthetic"})

    def test_nonrecursive_export_still_rejects_duplicate_names(self):
        self.run.return_value = response([{"key": "KEY", "value": VALUE}, {"key": "KEY", "value": VALUE}])
        self.invalid(message="export invalid",
                     action=lambda: hw.export_secrets("domain", TOKEN, "project", "dev", "/a", False))


if __name__ == "__main__":
    unittest.main()
