"""Synthetic selected-source execution tests. No network or live credentials."""
import json
import os
from pathlib import Path
import subprocess
import sys
import test_hw_secrets_collisions as base
import unittest

hw, response = base.hw, base.response
SW = ('SW_API_BASE', 'SW_CLIENT_ID', 'SW_CLIENT_SECRET')
SC = ('SENDCLOUD_PUBLIC_KEY', 'SENDCLOUD_SECRET_KEY')
FLAGS = ('--source', '/shopware-core:' + ','.join(SW), '--source', '/sendcloud:' + ','.join(SC))

class SelectedSourceTests(unittest.TestCase):
    setUp = base.CollisionTests.setUp
    tearDown = base.CollisionTests.tearDown
    run_command = base.CollisionTests.run_command

    def rows(self, keys, value=base.VALUE):
        return [{'key': key, 'value': value} for key in keys]

    def sources(self, second=None):
        self.cli.side_effect = [response(self.rows(SW) + self.rows(SC, base.OTHER) + self.rows(('EXTRA',))),
                                response(self.rows(SC, base.OTHER) + self.rows(SW, base.OTHER)) if second is None else second]

    def fail(self, flags=FLAGS, code=75):
        with self.assertRaises(SystemExit) as caught:
            self.run_command(*flags)
        self.assertEqual(caught.exception.code, code)
        self.exec.assert_not_called()
        self.assertEqual(self.stdout.getvalue(), '')

    def test_five_name_mapping_injects_only_selected_records(self):
        self.sources()
        self.run_command(*FLAGS)
        child = self.exec.call_args.args[2]
        self.assertEqual({k: child[k] for k in SW}, dict.fromkeys(SW, base.VALUE))
        self.assertEqual({k: child[k] for k in SC}, dict.fromkeys(SC, base.OTHER))
        self.assertNotIn('EXTRA', child)
        self.assertNotIn('INFISICAL_TOKEN', child)
        self.assertEqual(child['UNCHANGED'], 'ordinary')
        self.assertEqual(len(self.cli.call_args_list), 2)
        for call, path in zip(self.cli.call_args_list, ('/shopware-core', '/sendcloud')):
            args = call.args[0]
            self.assertEqual(args[args.index('--path') + 1], path)
            for flag in ('--recursive=false', '--include-imports=false', '--secret-overriding=false', '--expand=false'):
                self.assertIn(flag, args)

    def test_missing_second_source_cannot_be_rescued_by_parent_or_other_folder(self):
        os.environ.update(dict.fromkeys(SC, base.VALUE))
        self.sources(response(self.rows((SC[0],))))
        self.fail()
        self.assertIn(SC[1] + ' missing or empty in /sendcloud/dev', self.stderr.getvalue())

    def test_failed_second_folder_does_not_execute_partial_plan(self):
        self.sources(response([], rc=1))
        self.fail()
        self.assertEqual(self.stderr.getvalue(), 'export invalid\n')

    def test_empty_selected_value_blocks_execution(self):
        self.sources(response(self.rows(SC, '')))
        self.fail()

    def test_parent_and_both_dotenv_setdefault_cannot_override_selected_values(self):
        os.environ.update(dict.fromkeys(SW + SC, 'synthetic-parent'))
        self.sources()
        self.run_command(*FLAGS)
        child = self.exec.call_args.args[2]
        # Exactly the loader semantics verified in configure_launch_shipping_dhl.py:
        # .env first, .env.local second, both os.environ.setdefault.
        for source in ('synthetic-dotenv', 'synthetic-dotenv-local'):
            for key in SW + SC:
                child.setdefault(key, source)
        self.assertEqual([child[key] for key in SW], [base.VALUE] * 3)
        self.assertEqual([child[key] for key in SC], [base.OTHER] * 2)

    def test_invalid_mapping_rejected_before_credentials(self):
        bad = (('/x:KEY', '/y:KEY'), ('/x:KEY,KEY',), ('/x:KEY', '/x/:OTHER'),
               ('/x:',), ('/x:1KEY',), ('/x:INFISICAL_TOKEN',), ('/x:KEY\n',),
               ('relative:KEY',), ('/x/../y:KEY',), ('/x',))
        for sources in bad:
            self.fail(tuple(x for value in sources for x in ('--source', value)), 64)
        self.identity.assert_not_called(); self.login.assert_not_called(); self.cli.assert_not_called()

    def test_bare_source_or_typo_cannot_silently_omit_mapping(self):
        self.fail(('--source', '/shopware-core:' + ','.join(SW), '/sendcloud:' + ','.join(SC)), 64)
        self.identity.assert_not_called(); self.cli.assert_not_called()

    def test_single_source_options_cannot_weaken_selection(self):
        for extra in (('--path', '/'), ('--direct',), ('--strict',), ('--no-recursive',), ('--require', SW[0])):
            self.fail(FLAGS + extra, 64)
        self.identity.assert_not_called(); self.cli.assert_not_called()

    def test_unselected_duplicate_fails_closed_without_value_comparison(self):
        self.cli.side_effect = None
        self.cli.return_value = response(self.rows(SW) + self.rows(('EXTRA', 'EXTRA')))
        self.fail()

    def test_second_folder_malformed_output_stays_redacted(self):
        self.sources(response([{'key': SC[0], 'value': base.OTHER}, {'key': SC[1], 'value': {base.VALUE: base.TOKEN}}]))
        self.fail()
        self.assertEqual(self.stderr.getvalue(), 'export invalid\n')

    def test_prod_gate_unchanged(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_command(*FLAGS, env='prod')
        self.assertEqual(caught.exception.code, 77)
        self.identity.assert_not_called(); self.cli.assert_not_called(); self.exec.assert_not_called()

    def test_no_environment_variable_activates_sources(self):
        os.environ['HW_SECRETS_SOURCE'] = '/x:MISSING'
        self.run_command()
        self.exec.assert_called_once()
        self.assertEqual(self.cli.call_count, 1)

class CleanEnvironmentTests(unittest.TestCase):
    setUp = base.CollisionTests.setUp
    tearDown = base.CollisionTests.tearDown
    run_command = base.CollisionTests.run_command

    def arrange_slack(self):
        allowed = {"PATH", "HOME", "LANG", "LC_ALL", "TZ", "XDG_RUNTIME_DIR", "USER", "LOGNAME"}
        extras = {"SLACK_APP_TOKEN", "INFISICAL_TOKEN", "EXTRA_PARENT", "PYTHONPATH"}
        os.environ.clear()
        os.environ.update(dict.fromkeys(allowed | extras, base.VALUE))
        fetched = {"SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "EXTRA_EXPORT", "INFISICAL_TOKEN"}
        self.cli.return_value = response([{"key": key, "value": base.OTHER} for key in fetched])
        return allowed, extras, fetched

    def test_clean_selected_source_filters_inherited_and_exported_names(self):
        allowed, _, _ = self.arrange_slack()
        self.run_command("--clean-env", "--source", "/slack:SLACK_BOT_TOKEN")
        self.assertEqual(set(self.exec.call_args.args[2]), allowed | {"SLACK_BOT_TOKEN"})

    def test_clean_require_drops_unselected_exports(self):
        allowed, _, _ = self.arrange_slack()
        self.run_command("--clean-env", "--path", "/slack", "--direct", "--require", "SLACK_BOT_TOKEN")
        self.assertEqual(set(self.exec.call_args.args[2]), allowed | {"SLACK_BOT_TOKEN"})

    def test_default_keeps_inherited_names_and_legacy_exports(self):
        allowed, extras, fetched = self.arrange_slack()
        self.run_command("--path", "/slack", "--direct", "--require", "SLACK_BOT_TOKEN")
        self.assertEqual(set(self.exec.call_args.args[2]), (allowed | extras | fetched) - {"INFISICAL_TOKEN"})

    def test_clean_without_selection_is_usage_error_before_login(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_command("--clean-env")
        self.assertEqual(caught.exception.code, 64)
        self.login.assert_not_called()
        self.exec.assert_not_called()


def test_clean_env_reaches_a_real_child_process(tmp_path):
    # Finding R2-5 (Codex r1): the mocked-execvpe tests above prove the
    # built environment; this one proves the real one. A real subprocess
    # runs hw_secrets run --clean-env --source /slack:SLACK_BOT_TOKEN with a
    # fake infisical CLI on PATH, offline login seams and inherited
    # fictional extras; the exec'd child (no mocks anywhere in between)
    # prints its environment KEY NAMES and they must be exactly the
    # documented allowlist plus SLACK_BOT_TOKEN. Values are never printed.
    fake_cli = tmp_path / "infisical"
    rows = [{"key": key, "value": base.OTHER} for key in
            ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "EXTRA_EXPORT", "INFISICAL_TOKEN")]
    fake_cli.write_text(f"#!{sys.executable}\nprint({json.dumps(rows)!r})\n", encoding="utf-8")
    fake_cli.chmod(0o700)

    allowed = dict.fromkeys(("LANG", "LC_ALL", "TZ", "USER", "LOGNAME"), "C")
    allowed.update(PATH=str(tmp_path), HOME=str(tmp_path), XDG_RUNTIME_DIR=str(tmp_path))
    extras = dict.fromkeys(("INFISICAL_TOKEN", "SLACK_APP_TOKEN", "EXTRA_PARENT", "PYTHONPATH"), base.VALUE)
    from tools import hw_secrets as hw

    bootstrap = (
        "import sys; from tools import hw_secrets as hw; "
        f"hw.load_map = lambda: {base.MAP!r}; hw.load_identity = dict; "
        f"hw.login = lambda *args: {base.TOKEN!r}; hw.main(sys.argv[1:])"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", bootstrap, "run", "--project", "demo", "--env", "dev",
         "--clean-env", "--source", "/slack:SLACK_BOT_TOKEN", "--", sys.executable, "-B",
         "-c", "import os; print(*sorted(os.environ), sep='\\n')"],
        cwd=Path(hw.__file__).resolve().parents[1], env=allowed | extras,
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0
    assert proc.stderr == ""
    assert proc.stdout.splitlines() == sorted(allowed.keys() | {"SLACK_BOT_TOKEN"})


if __name__ == '__main__':
    unittest.main()
