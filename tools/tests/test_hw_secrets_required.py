"""Synthetic required-name validation; no credentials or service access."""
import os
import unittest
import test_hw_secrets_collisions as base

hw, response = base.hw, base.response


class RequiredSourceTests(unittest.TestCase):
    setUp = base.CollisionTests.setUp
    tearDown = base.CollisionTests.tearDown
    run_command = base.CollisionTests.run_command
    export_command = base.CollisionTests.export_command

    def required_failure(self, action, code=75, message="BLOCKED: MISSING missing in /scope/dev"):
        self.stdout.seek(0); self.stdout.truncate()
        self.stderr.seek(0); self.stderr.truncate()
        with self.assertRaises(SystemExit) as caught:
            action()
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.stdout.getvalue(), "")
        if message:
            self.assertEqual(self.stderr.getvalue().strip(), message)
        self.exec.assert_not_called()

    def test_required_name_cannot_be_masked_by_inherited_environment(self):
        os.environ["MISSING"] = base.OTHER
        self.required_failure(lambda: self.run_command("--direct", "--path", "/scope", "--require", "MISSING"))

    def test_present_selected_name_overwrites_inherited_value(self):
        os.environ["KEY"] = base.OTHER
        self.run_command("--direct", "--path", "/scope", "--require", "KEY")
        self.assertEqual(self.exec.call_args.args[2]["KEY"], base.VALUE)

    def test_repeatable_required_flags_check_every_name(self):
        self.required_failure(lambda: self.run_command("--direct", "--path", "/scope", "--require", "KEY", "--require=MISSING"))

    def test_repeated_same_required_name_is_harmless(self):
        self.run_command("--direct", "--path", "/scope", "--require", "KEY", "--require=KEY")
        self.exec.assert_called_once()

    def test_missing_check_preserves_existing_file_and_inode(self):
        self.out.write_text("old\n"); self.out.chmod(0o600)
        inode = self.out.stat().st_ino
        self.required_failure(lambda: self.export_command("--direct", "--path", "/scope", "--require", "MISSING"))
        self.assertEqual(self.out.read_text(), "old\n")
        self.assertEqual(self.out.stat().st_ino, inode)
        self.assertEqual(list(self.tmp.iterdir()), [self.out])

    def test_missing_check_does_not_create_new_file(self):
        self.required_failure(lambda: self.export_command("--direct", "--path", "/scope", "--require", "MISSING"))
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_presence_only_accepts_empty_selected_value(self):
        self.cli.return_value = response([{"key": "KEY", "value": ""}])
        self.run_command("--direct", "--path", "/scope", "--require", "KEY")
        self.assertEqual(self.exec.call_args.args[2]["KEY"], "")

    def test_required_key_syntax_rejected_before_credentials(self):
        for name in ("", "A=B", "A\nB", "A B", "1KEY", "KEY,OTHER", "КЛЮЧ", "--path"):
            self.required_failure(lambda: self.run_command("--direct", "--path", "/scope", "--require=" + name), 64, None)
        self.identity.assert_not_called(); self.login.assert_not_called(); self.cli.assert_not_called()

    def test_require_without_direct_rejected_before_credentials(self):
        for flags in (("--require", "KEY"), ("--strict", "--require", "KEY"), ("--no-recursive", "--path", "/scope", "--require", "KEY")):
            self.required_failure(lambda: self.run_command(*flags), 64, None)
        self.identity.assert_not_called(); self.cli.assert_not_called()

    def test_direct_still_requires_explicit_path(self):
        self.required_failure(lambda: self.run_command("--direct", "--require", "KEY"), 64, None)
        self.identity.assert_not_called(); self.cli.assert_not_called()

    def test_direct_duplicate_fails_before_requirement_can_select_winner(self):
        self.cli.return_value = response([{"key": "KEY", "value": base.VALUE}, {"key": "KEY", "value": base.OTHER}])
        self.required_failure(lambda: self.run_command("--direct", "--path", "/scope", "--require", "KEY"), message="export invalid")

    def test_required_flag_never_reaches_infisical_cli(self):
        self.export_command("--direct", "--path", "/scope", "--require", "KEY")
        self.assertNotIn("--require", self.cli.call_args.args[0])
        self.assertEqual(self.out.read_text(), "KEY=" + base.VALUE + "\n")

    def test_sorted_first_missing_name_is_order_independent(self):
        for names in (("Z", "A"), ("A", "Z")):
            self.required_failure(lambda: self.run_command("--direct", "--path", "/scope", "--require", names[0], "--require", names[1]), message="BLOCKED: A missing in /scope/dev")

    def test_prod_gate_preserved(self):
        self.required_failure(lambda: self.run_command("--direct", "--path", "/scope", "--require", "KEY", env="prod"), 77, None)
        self.identity.assert_not_called(); self.cli.assert_not_called()

    def test_empty_export_keeps_generic_export_error(self):
        self.cli.return_value = response([])
        self.required_failure(lambda: self.run_command("--direct", "--path", "/scope", "--require", "KEY"), message="export invalid")

    def test_no_environment_activates_required_validation(self):
        os.environ["HW_SECRETS_REQUIRE"] = "MISSING"
        self.run_command("--direct", "--path", "/scope")
        self.exec.assert_called_once()


if __name__ == "__main__":
    unittest.main()
