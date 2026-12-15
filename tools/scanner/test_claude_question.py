"""User-supplied menu reproduction; not claimed as an official TTY contract."""
import json
from pathlib import Path
import tempfile
import unittest
from scanner_v31 import Monitor, classify
from test_scanner_patch1 import cfg, TailNative, msg
from test_scanner_v31 import DualNative
import test_scanner_review_regressions as main_fixture
from test_scanner_review_regressions import PollingNative, Clock

MENU = '1 codex-rescue (Recommended)\n2 /codex:review\n3 Type something'


class ClaudeQuestionTests(unittest.TestCase):
    def test_observed_menu_with_or_without_tool_marker(self):
        for text in (MENU, 'AskUserQuestion\n' + MENU,
                     'AskUserQuestion:\nWhich skill?\n' + MENU,
                     MENU.replace('\n', ', '), '\x1b[32m' + MENU + '\x1b[0m',
                     '❯ ' + MENU + '\nEnter to select · Esc to cancel'):
            with self.subTest(text=text):
                label = classify(text, {'connected': True}, [])
                self.assertEqual(label['attention'], 'question')
                self.assertFalse(label['hard_attention'])
                self.assertTrue(label['ambiguous'])

    def test_ordinary_and_historical_text_is_not_a_menu_question(self):
        for text in ('AskUserQuestion', '1 build\n2 test\n3 deploy', '1 Build (Recommended)\n2 Test\n3 Deploy',
                     '> ' + MENU.replace('\n', '\n> '),
                     '```text\n' + MENU + '\n```', '```text\n' + MENU,
                     'Example:\n' + MENU, 'Historical menu:\n' + MENU,
                     MENU + '\nNow compiling the selected project',
                     '1 codex-rescue (Recommended)\n3 Type something',
                     '1 Type something\n2 Continue', 'Read AskUserQuestion documentation'):
            with self.subTest(text=text):
                self.assertIsNone(classify(text, {'connected': True}, [])['attention'])

    def test_monitor_stream_menu_dedup_clear_new_question_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            native = TailNative(); monitor = Monitor(cfg(), directory, native)
            monitor.tick(); seen = []; monitor.on_pending = seen.append
            native.tail = MENU.splitlines(); monitor.tick()
            self.assertEqual(len(monitor.state.data['pending']), 1)
            first = next(iter(monitor.state.data['pending'].values()))['effect_id']
            monitor.tick()
            self.assertEqual(len(seen), 1)
            restarted = Monitor(cfg(), directory, native); restarted.tick()
            self.assertEqual(next(iter(restarted.state.data['pending'].values()))['effect_id'], first)
            native.tail = ['Now compiling']; restarted.tick()
            native.tail = MENU.splitlines(); restarted.tick()
            self.assertEqual(len(restarted.state.data['pending']), 2)
            for name in ('facts.jsonl', 'attention.jsonl', 'state.json'):
                self.assertNotIn('codex-rescue', (Path(directory) / name).read_text())
            self.assertEqual(seen[0]['text'], 'Attention requires review')
            self.assertTrue(all(entry['stage'] == 'detected' for entry in restarted.state.data['pending'].values()))

    def test_prefix_inline_and_terminal_links(self):
        for text in ('AskUserQuestion: ' + MENU.replace('\n', ', '),
                     '\x1b]8;;https://example.invalid\x07' + MENU + '\x1b]8;;\x07'):
            self.assertEqual(classify(text, {}, [])['attention'], 'question')

    def test_historical_menu_heading_without_colon(self):
        for prefix in ('Historical menu', 'The previous menu was', 'The menu shown earlier:'):
            self.assertIsNone(classify(prefix + '\n' + MENU, {}, [])['attention'])

    def test_changed_question_same_cursor_has_new_bound_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            class FixedCursor(TailNative):
                def call(self, command, flags=(), timeout=8):
                    result, elapsed = super().call(command, flags, timeout)
                    if command == ('terminal', 'read'):
                        result['result']['terminal']['nextCursor'] = '1'
                        result['result']['terminal']['latestCursor'] = '1'
                    return result, elapsed
            native = FixedCursor(); monitor = Monitor(cfg(), directory, native); monitor.tick()
            native.tail = ('Which skill?\n' + MENU).splitlines(); monitor.tick()
            first = set(monitor.state.data['pending'])
            native.tail = ('Which reviewer?\n' + MENU).splitlines(); monitor.tick()
            self.assertEqual(len(monitor.state.data['pending']), 2)
            self.assertTrue(first < set(monitor.state.data['pending']))

    def test_menu_upgrade_to_verified_hook_does_not_make_second_question(self):
        with tempfile.TemporaryDirectory() as directory:
            class WithWait(TailNative):
                wait = None
                def call(self, command, flags=(), timeout=8):
                    result, elapsed = super().call(command, flags, timeout)
                    if command in (('terminal', 'list'), ('terminal', 'show')):
                        value = result['result']
                        meta = value['terminals'][0] if command == ('terminal', 'list') else value['terminal']
                        meta['agentWait'] = self.wait
                    return result, elapsed
            native = WithWait(); monitor = Monitor(cfg(), directory, native); monitor.tick()
            native.tail = MENU.splitlines(); monitor.tick()
            first = next(iter(monitor.state.data['pending'].values()))['effect_id']
            native.wait = {'source':'prompt-text', 'since':1000}; native.tail=[]; monitor.tick()
            native.wait = {'source':'hook', 'since':1000}; monitor.tick()
            self.assertEqual(len(monitor.state.data['pending']), 1)
            self.assertEqual(next(iter(monitor.state.data['pending'].values()))['effect_id'], first)
            native.wait = {'source':'hook', 'since':2000}; monitor.tick()
            self.assertEqual(len(monitor.state.data['pending']), 2)

    def test_hook_read_failure_and_backoff_preserve_question_but_not_text_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            class FailedRead(DualNative):
                fail = False
                def call(self, command, flags=()):
                    if self.fail and command == ('terminal', 'read'): raise ValueError('synthetic-read-error')
                    return super().call(command, flags)
            native = FailedRead(); monitor = Monitor(cfg(inbox_handles=[]), directory, native); monitor.tick()
            native.fail = True; native.wait = {'source':'hook','since':1000}
            first = monitor.tick()['sessions'][0]
            self.assertEqual(first['state'], 'waiting_interactive')
            self.assertEqual(first['content_coverage'], 'unknown')
            second = monitor.tick()['sessions'][0]
            self.assertEqual(second['state'], 'waiting_interactive')
            self.assertEqual(second['content_coverage'], 'backoff')
            self.assertEqual(len(monitor.state.data['pending']), 1)
            self.assertEqual(next(iter(monitor.state.data['pending'].values()))['stage'], 'detected')

    def test_actual_main_menu_detection_and_replay_do_not_expose_menu(self):
        with tempfile.TemporaryDirectory() as directory:
            class MenuPoll(PollingNative):
                def call(self, command, flags=(), timeout=8):
                    result, elapsed = super().call(command, flags, timeout)
                    if command == ('terminal', 'read'):
                        result['result']['terminal']['tail'] = MENU.splitlines() if self.poll >= 2 else []
                    return result, elapsed
            driver = main_fixture.ReviewRegressionTests()
            notifications, raw = driver.run_main(Path(directory), MenuPoll(), Clock(), inbox_handles=[], run_bindings={})
            self.assertGreaterEqual(len(notifications), 3)
            self.assertEqual(len({row['effect_id'] for row in notifications}), 1)
            self.assertNotIn('codex-rescue', raw)
            self.assertTrue(all(row['category']=='question' for row in notifications))

    def test_snapshot_old_menu_followed_by_work_and_repaint_has_no_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            class Screen(TailNative):
                def call(self, command, flags=(), timeout=8):
                    result, elapsed = super().call(command, flags, timeout)
                    if command == ('terminal', 'read'):
                        result['result']['terminal']['source'] = 'screen'
                    return result, elapsed
            native = Screen(); native.tail = (MENU + '\nNow compiling 1').splitlines()
            monitor = Monitor(cfg(inbox_handles=[]), directory, native); monitor.tick()
            native.tail[-1] = 'Now compiling 2'; monitor.tick()
            self.assertEqual(monitor.state.data['pending'], {})

    def test_snapshot_selector_repaint_retains_question_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            class Screen(TailNative):
                def call(self, command, flags=(), timeout=8):
                    result, elapsed = super().call(command, flags, timeout)
                    if command == ('terminal', 'read'):
                        result['result']['terminal']['source'] = 'screen'
                    return result, elapsed
            native = Screen(); monitor = Monitor(cfg(inbox_handles=[]), directory, native); monitor.tick()
            native.tail = ['❯ ' + MENU.splitlines()[0]] + MENU.splitlines()[1:]; monitor.tick()
            first = next(iter(monitor.state.data['pending'].values()))['effect_id']
            native.tail = [MENU.splitlines()[0], '❯ ' + MENU.splitlines()[1], MENU.splitlines()[2]]; monitor.tick()
            self.assertEqual(len(monitor.state.data['pending']), 1)
            self.assertEqual(next(iter(monitor.state.data['pending'].values()))['effect_id'], first)

    def test_observed_blank_screen_ends_episode_but_empty_stream_does_not(self):
        for source in ('screen', 'stream'):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                class ReadSource(TailNative):
                    def call(self, command, flags=(), timeout=8):
                        result, elapsed = super().call(command, flags, timeout)
                        if command == ('terminal', 'read'):
                            result['result']['terminal']['source'] = source
                        return result, elapsed
                native = ReadSource(); monitor = Monitor(cfg(inbox_handles=[]), directory, native); monitor.tick()
                native.tail = MENU.splitlines(); monitor.tick()
                native.tail = []; monitor.tick()
                self.assertEqual(next(iter(monitor.state.data['sources'].values()))['menu_active'], source != 'screen')
                native.tail = MENU.splitlines(); monitor.tick()
                self.assertEqual(len(monitor.state.data['pending']), 2 if source == 'screen' else 1)

    def test_history_heading_beyond_three_lines_is_not_current_question(self):
        for heading in ('Documentation:', 'Example:', 'Historical menu:'):
            text = heading + '\nFirst some prose.\nSecond some prose.\nThird some prose.\n' + MENU
            self.assertIsNone(classify(text, {}, [])['attention'])

    def test_question_before_tool_marker_changes_monitor_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            native = TailNative(); monitor = Monitor(cfg(), directory, native); monitor.tick()
            native.tail = ('Which skill?\nAskUserQuestion\n' + MENU).splitlines(); monitor.tick()
            first = set(monitor.state.data['pending'])
            native.tail = ('Which project?\nAskUserQuestion\n' + MENU).splitlines(); monitor.tick()
            self.assertEqual(len(monitor.state.data['pending']), 2)
            self.assertTrue(first < set(monitor.state.data['pending']))

    def test_screen_documentation_delta_cannot_bypass_full_snapshot(self):
        for with_inbox in (False, True):
            with self.subTest(with_inbox=with_inbox), tempfile.TemporaryDirectory() as directory:
                class ScreenInbox(TailNative):
                    messages = []
                    def call(self, command, flags=(), timeout=8):
                        if command == ('orchestration', 'inbox'):
                            return {'result': {'messages': self.messages}}, 1
                        result, elapsed = super().call(command, flags, timeout)
                        if command == ('terminal', 'read'):
                            result['result']['terminal']['source'] = 'screen'
                        return result, elapsed
                native = ScreenInbox()
                prefix = ['Documentation:', 'These are the available options.',
                          'Select one when prompted.', 'Example follows.']
                native.tail = prefix
                monitor = Monitor(cfg(inbox_handles=['t'] if with_inbox else [], run_bindings={}), directory, native)
                monitor.tick()
                native.tail = prefix + MENU.splitlines()
                if with_inbox:
                    native.messages = [msg('independent-question', 1, 'Choose task', to='t')]
                monitor.tick()
                self.assertEqual(len(monitor.state.data['pending']), 1 if with_inbox else 0)
                self.assertFalse(next(iter(monitor.state.data['sources'].values()))['menu_active'])
                if with_inbox:
                    self.assertTrue(all(e['kind']=='question' for e in monitor.state.data['pending'].values()))

    def test_authoritative_wait_and_inbox_keep_priority_over_menu_inference(self):
        for source in ('hook', 'prompt-text', 'title'):
            label = classify(MENU, {'agentWait': {'source': source, 'since': 1000}}, [])
            self.assertEqual(label['state'], 'waiting_interactive')
            self.assertTrue(label['hard_attention'])
        label = classify(MENU, {}, [{'type': 'decision_gate'}])
        self.assertEqual(label['state'], 'waiting')
        self.assertTrue(label['hard_attention'])
        self.assertIsNone(classify('', {'nativeState': 'waiting'}, [])['attention'])
