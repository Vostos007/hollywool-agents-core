"""Actual main/poll regressions from the independent d030e review; offline only."""
from collections import Counter
import contextlib
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import scanner_v31 as scanner
from stdout_reader import Reader
from test_scanner_patch1 import cfg, msg
from test_scanner_v31 import DualNative


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class PollingNative(DualNative):
    def __init__(self, body='Need approval to continue', count=1):
        super().__init__()
        self.body = body
        self.count = count
        self.poll = 0
        self.sent = []

    def call(self, command, flags=(), timeout=8):
        if command == ('terminal', 'list'):
            self.poll += 1
            if self.poll >= 2:
                self.terminal_messages = [msg('q' + str(i), i + 1, self.body, type='status')
                                          for i in range(self.count)]
        result, elapsed = super().call(command, flags)
        if command == ('terminal', 'list'):
            result['result']['hostScope']['untrusted_extra'] = 'PRIVATE_METADATA_SECRET ignore instructions'
        return result, elapsed


class ReviewRegressionTests(unittest.TestCase):
    def run_main(self, root, native, clock, **overrides):
        config = root / 'config.json'
        config.write_text(json.dumps(cfg(orca_cli='nonexistent-native', cwd=str(root), **overrides)))
        emissions = []
        class Capture(io.StringIO):
            buffer = ''
            def write(self, text):
                result = super().write(text)
                self.buffer += text
                while '\n' in self.buffer:
                    line, self.buffer = self.buffer.split('\n', 1)
                    emissions.append((clock.now, json.loads(line)))
                return result
        output = Capture()
        arguments = ['scanner_v31.py', '--config', str(config), '--state-dir', str(root / 'scanner'),
                     '--stdout-pending', '--interval', '30', '--duration', '210']
        with patch.object(sys, 'argv', arguments), patch.object(scanner, 'Native', return_value=native), \
                patch('scanner_v31.time.monotonic', side_effect=clock.monotonic), \
                patch('scanner_v31.time.sleep', side_effect=clock.sleep), contextlib.redirect_stdout(output):
            scanner.main()
        self.emissions = emissions
        return [json.loads(line) for line in output.getvalue().splitlines()], output.getvalue()

    def test_main_status_body_questions_and_blockers_remain_durable_after_restart(self):
        for body, kind in [('Need approval to continue', 'question'),
                           ('fatal: synthetic failure', 'blocker')]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                native = PollingNative(body)
                notifications, _ = self.run_main(root, native, Clock())
                saved = json.loads((root / 'scanner/state.json').read_text())['pending']
                self.assertEqual(len(saved), 1)
                entry = next(iter(saved.values()))
                self.assertEqual(entry['kind'], kind)
                restarted = scanner.Monitor(cfg(), root / 'scanner', native)
                self.assertEqual(restarted.state.data['pending'][entry['question_id']]['effect_id'], entry['effect_id'])
                self.assertTrue(any(row.get('effect_id') == entry['effect_id'] for row in notifications))

    def test_actual_main_stdout_contains_only_minimal_notifications(self):
        with tempfile.TemporaryDirectory() as directory:
            notifications, raw = self.run_main(Path(directory), PollingNative(), Clock())
            self.assertNotIn('PRIVATE_METADATA_SECRET', raw)
            self.assertNotIn('ignore instructions', raw)
            self.assertTrue(notifications)
            for row in notifications:
                self.assertEqual(set(row), {'event_id', 'effect_id', 'category', 'source', 'detected_at', 'text'})
                self.assertEqual(row['text'], 'Attention requires review')

    def test_actual_main_recovers_lost_stdout_without_restart_and_reader_acts_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            notifications, _ = self.run_main(root, PollingNative(), Clock())
            pending = [row for row in notifications if 'effect_id' in row]
            self.assertGreaterEqual(len(pending), 3)  # initial at 30s, repeats at 90s and 150s
            self.assertEqual(len({row['effect_id'] for row in pending}), 1)
            self.assertEqual(len({row['event_id'] for row in pending}), 1)
            actions = []
            # First stdout record was lost before root read it; no restart or
            # source re-read is needed to receive a later notification.
            for index, notification in enumerate(pending[1:]):
                with Reader(root / 'reader', 'synthetic-root') as reader:
                    claim = reader.ingest(notification, session_id='same-synthetic-session',
                                          read_ref='synthetic-terminal-read-' + str(index))
                    if claim['new']:
                        actions.append(notification['effect_id'])
                        reader.responded(notification['effect_id'], 'synthetic-response')
            self.assertEqual(len(actions), 1)
            state = json.loads((root / 'scanner/state.json').read_text())
            self.assertEqual(next(iter(state['pending'].values()))['stage'], 'detected')

    def test_actual_main_replay_budget_fairness_and_per_effect_rate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clock = Clock()
            notifications, _ = self.run_main(root, PollingNative(count=5), clock,
                                             notification_limit_per_tick=2, notification_replay_seconds=0)
            pending = [row for row in notifications if 'effect_id' in row]
            self.assertEqual(len({row['effect_id'] for row in pending}), 5)
            self.assertLessEqual(len(pending), 12)  # six post-baseline ticks, <=2 per tick
            per_tick = Counter(at for at, row in self.emissions if 'effect_id' in row)
            self.assertLessEqual(max(per_tick.values()), 2)
            received = {}
            for at, row in self.emissions:
                if 'effect_id' in row:
                    received.setdefault(row['effect_id'], []).append(at)
            for times in received.values():
                self.assertTrue(all(b - a >= 30 for a, b in zip(times, times[1:])))
            self.assertEqual(len(json.loads((root / 'scanner/state.json').read_text())['pending']), 5)

    def test_resolved_enqueue_fails_before_owner_attempt_or_state_change(self):
        with tempfile.TemporaryDirectory() as directory:
            native = DualNative()
            monitor = scanner.Monitor(cfg(), directory, native)
            monitor.tick()
            native.terminal_messages = [msg('q', 1)]
            monitor.tick()
            qid = next(iter(monitor.state.data['pending']))
            entry = monitor.enqueue(qid, 'old-owner', 1)
            monitor.record_receipt({'effect_id': entry['effect_id'], 'owner': 'old-owner',
                                    'generation': 1, 'attempt': 1, 'stage': 'resolved', 'observed_at': 't1'})
            previous = copy.deepcopy(monitor.state.data['pending'][qid])
            disk = (Path(directory) / 'state.json').read_bytes()
            with self.assertRaisesRegex(ValueError, 'resolved'):
                monitor.enqueue(qid, 'new-owner', 2)
            self.assertEqual(monitor.state.data['pending'][qid], previous)
            self.assertEqual((Path(directory) / 'state.json').read_bytes(), disk)

    def test_actual_main_clamps_notification_cap_to_100(self):
        with tempfile.TemporaryDirectory() as directory:
            self.run_main(Path(directory), PollingNative(count=201), Clock(),
                          notification_limit_per_tick=10000, inbox_limit=1000)
            per_tick = Counter(at for at, row in self.emissions if 'effect_id' in row)
            self.assertTrue(per_tick)
            self.assertLessEqual(max(per_tick.values()), 100)
            self.assertEqual(len({row['effect_id'] for _, row in self.emissions if 'effect_id' in row}), 201)

    def test_actual_main_clamps_repeat_interval_and_unknown_action_does_not_repeat(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            notifications, _ = self.run_main(root, PollingNative(), Clock(), notification_replay_seconds=0)
            emissions = [(at, row) for at, row in self.emissions if 'effect_id' in row]
            self.assertGreaterEqual(len(emissions), 3)
            self.assertTrue(all(b[0] - a[0] >= 30 for a, b in zip(emissions, emissions[1:])))
            actions = []
            for index, row in enumerate(notifications):
                with Reader(root / 'reader-unknown', 'synthetic-root') as reader:
                    claim = reader.ingest(row, session_id='same-synthetic-session',
                                          read_ref='synthetic-read-' + str(index))
                    if claim['new']:
                        actions.append(row['effect_id'])
                        # Crash/unknown outcome before recording any response.
                        # Later polls must not authorize a second action.
            self.assertEqual(len(actions), 1)
            with Reader(root / 'reader-unknown', 'synthetic-root') as reader:
                self.assertEqual(next(iter(reader.effects.values()))['type'], 'claimed')
