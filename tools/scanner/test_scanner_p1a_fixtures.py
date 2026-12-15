"""P1a offline acceptance fixtures from dot (SCANNER-P1A-FIXTURES-dot.md).

One test class per fixture, named fixture_01..fixture_10 per the lane amend.
All offline: no real send, no ACK, no paid calls, transport stays stub/disabled.
Process-crash recovery only — power loss is NOT proven anywhere here
(state.save fsyncs the file but not the parent directory).
"""
import tempfile
import unittest
from pathlib import Path

from scanner_v31 import Monitor, cursor_key
from outbox import (apply_receipt, advance, bind_owner, mark_launch_failed,
                    mark_unknown, new_entry, record_review, redeliver)
from transport_stub import StubTransport
from test_scanner_v31_frames import Native
from test_scanner_v31 import DualNative
from test_scanner_patch1 import cfg, msg, rows, session


def question(d, n, body='Need approval', id='q', sequence=1):
    """Baseline tick + one terminal-inbox question; returns (monitor, native, qid)."""
    m = Monitor(cfg(), d, n)
    m.tick()
    n.terminal_messages = [{**msg(id, sequence, body), 'to_handle': 't'}]
    m.tick()
    qid = list(m.state.data['pending'])[0]
    return m, n, qid


class fixture_01(unittest.TestCase):
    """Commit event/outbox/cursor is atomic: a crash at any boundary never loses attention."""

    def test_crash_after_journal_commit_before_projections(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m = Monitor(cfg(), d, n)
            m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval'), 'to_handle': 't'}]
            def boom(row):
                raise RuntimeError('crash_before_projections')
            m.events.emit = boom
            m.attention.emit = boom
            with self.assertRaises(RuntimeError):
                m.tick()
            self.assertTrue((Path(d) / 'facts.jsonl').read_text().strip())  # journal committed
            m2 = Monitor(cfg(), d, n)  # replay restores both projections
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)
            self.assertEqual(len(rows(Path(d) / 'events.jsonl')), 1)
            self.assertTrue(m2.state.data['pending'])
            self.assertEqual(m2.tick()['events'], [])

    def test_crash_after_projections_before_state_save(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m = Monitor(cfg(), d, n)
            m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval'), 'to_handle': 't'}]
            def boom():
                raise RuntimeError('crash_before_checkpoint')
            m.state.save = boom
            with self.assertRaises(RuntimeError):
                m.tick()
            m2 = Monitor(cfg(), d, n)
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)  # attention never lost
            key = cursor_key('r', {'handle': 't', 'incarnationId': 'i'})
            self.assertEqual(m2.state.data['sources'][key]['cursor'], '1')  # cursor recovered
            self.assertEqual(m2.tick()['events'], [])

    def test_partial_journal_line_repaired_next_fact_committed(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n)
            with (Path(d) / 'facts.jsonl').open('a') as f:  # torn write in the middle
                f.write('{"tx_id": "torn", "event":')
            n.terminal_messages = [{**msg('q', 1, 'Need approval for Y'), 'to_handle': 't'}]
            m2 = Monitor(cfg(), d, n)  # repair + replay over the torn line
            def boom():
                raise RuntimeError('crash_before_checkpoint')
            m2.state.save = boom
            with self.assertRaises(RuntimeError):  # new fact committed, checkpoint did not land
                m2.tick()
            m3 = Monitor(cfg(), d, n)  # restart: only the repaired journal carries the new fact
            alerts = rows(Path(d) / 'attention.jsonl')
            self.assertEqual(len(alerts), 2)  # attention not lost, new effect present
            entry = m3.state.data['pending'][qid]
            self.assertEqual(entry['effects'], 2)  # journal round-trip over the torn write
            self.assertEqual(len([tx for tx in m3.facts.rows if tx.get('event')]), 2)  # journal itself: both txs valid


class fixture_02(unittest.TestCase):
    """Crash after successful send but before a receipt -> reconciliation, not a resend."""

    def test_redelivery_after_reconnect_is_same_effect(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n)
            m.enqueue(qid, 'worker-a', 3)  # the send
            effect = m.state.data['pending'][qid]['effect_id']
            m2 = Monitor(cfg(), d, n)  # crash/restart: reconciliation, not a new send identity
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)
            m2.redeliver(qid)
            entry = m2.state.data['pending'][qid]
            self.assertEqual(entry['effect_id'], effect)  # same effect
            self.assertEqual(entry['attempts'], 1)  # logical task attempt unchanged (P1.6)
            self.assertEqual(entry['transport_retries'], 1)  # transport retry counted separately
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)  # no new effect row
            self.assertEqual(m2.transport.send(entry)['reason'], 'transport_disabled')


class fixture_03(unittest.TestCase):
    """Unknown delivery outcome stays unknown, backoff bounded, no new effect."""

    def test_unknown_outcome_reconciliation_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n)
            m.enqueue(qid, 'worker-a', 1)
            effect = m.state.data['pending'][qid]['effect_id']
            m.mark_delivery_unknown(qid, 'native_timeout')
            entry = m.state.data['pending'][qid]
            self.assertEqual(entry['delivery'], 'unknown')
            self.assertEqual(entry['stage'], 'enqueued')  # unknown is not a stage transition
            for _ in range(10):  # hammer reconciliation: transport retry backoff must be bounded
                m.redeliver(qid)
            entry = m.state.data['pending'][qid]
            self.assertEqual(entry['attempts'], 1)  # logical task attempt never grew
            self.assertEqual(entry['transport_retries'], 5)  # outbox_max_attempts default cap
            self.assertEqual(entry['delivery'], 'backoff_capped')
            self.assertEqual(entry['effect_id'], effect)  # no new effect ever
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)


class fixture_04(unittest.TestCase):
    """Identical persistent wait -> one pending decision; new questionID with the same
    text -> a new decision."""

    def test_same_wait_one_pending_new_wait_new_decision(self):
        with tempfile.TemporaryDirectory() as d:
            n = Native()
            m = Monitor(cfg(), d, n)
            m.tick()
            n.wait = {'source': 'prompt-text', 'reason': 'agent-approval-prompt', 'since': 1000}
            m.tick()
            m.tick()  # same persistent wait
            self.assertEqual(len(m.state.data['pending']), 1)
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)
            n.wait = None
            m.tick()
            n.wait = {'source': 'prompt-text', 'reason': 'agent-approval-prompt', 'since': 2000}
            m.tick()
            self.assertEqual(len(m.state.data['pending']), 2)  # new decision, new identity
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 2)

    def test_new_question_id_same_text_is_new_decision(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m = Monitor(cfg(), d, n)
            m.tick()
            n.terminal_messages = [{**msg('q1', 1, 'Need approval'), 'to_handle': 't'}]
            m.tick()
            n.terminal_messages = [{**msg('q2', 2, 'Need approval'), 'to_handle': 't'}]
            m.tick()
            self.assertEqual(len(m.state.data['pending']), 2)


class fixture_05(unittest.TestCase):
    """Same messageID with a new substantive fingerprint updates pending and is not
    lost; a read/delivery-only change never re-alerts."""

    def test_same_id_new_fingerprint_updates_pending(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n, body='Need approval for X')
            n.terminal_messages = [{**msg('q', 1, 'Need approval for Y'), 'to_handle': 't'}]
            m.tick()
            entry = m.state.data['pending'][qid]
            self.assertEqual(entry['effects'], 2)  # pending updated, not lost
            self.assertEqual(entry['question_id'], qid)
            alerts = rows(Path(d) / 'attention.jsonl')
            self.assertEqual(len(alerts), 2)
            self.assertEqual(alerts[0]['question_id'], alerts[1]['question_id'])

    def test_read_and_delivery_only_change_does_not_realert(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n)
            before = m.state.data['pending'][qid]['effect_id']
            n.terminal_messages = [{**msg('q', 1, 'Need approval', to='t'), 'read': 1,
                                    'delivery_contract': 'other-transport'}]
            r = m.tick()
            self.assertEqual(r['events'], [])  # transport-only change: no new fact
            self.assertEqual(m.state.data['pending'][qid]['effect_id'], before)
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)


class fixture_06(unittest.TestCase):
    """Run owner/generation change or terminal incarnation change requires a route
    check; delivery to both owners is excluded."""

    def test_rebind_single_owner_and_receipt_route_check(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n)
            m.enqueue(qid, 'worker-old', 1)
            m.enqueue(qid, 'worker-new', 2)  # rebind: exactly one owner, attempt reset
            entry = m.state.data['pending'][qid]
            self.assertEqual(entry['owner'], 'worker-new')  # dual delivery excluded
            self.assertEqual(entry['generation'], 2)
            self.assertEqual(entry['attempts'], 2)
            effect = entry['effect_id']
            res = m.record_receipt({'effect_id': effect, 'owner': 'worker-old', 'generation': 2,
                                    'attempt': 2, 'stage': 'consumed'})
            self.assertEqual(res['reason'], 'stale_receipt_other_owner')
            res = m.record_receipt({'effect_id': effect, 'owner': 'worker-new', 'generation': 1,
                                    'attempt': 2, 'stage': 'consumed'})
            self.assertEqual(res['reason'], 'stale_receipt_other_generation')

    def test_terminal_incarnation_fences_route(self):
        self.assertNotEqual(cursor_key('r', {'handle': 't', 'incarnationId': 'i'}),
                            cursor_key('r', {'handle': 't', 'incarnationId': 'j'}))


class fixture_07(unittest.TestCase):
    """An old resolved receipt does not close a new attempt or new SHA; replaying an
    old log line does not finish the wait."""

    def test_new_sha_open_after_old_resolved_receipt_and_restart(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n, body='Need approval for X')
            m.enqueue(qid, 'worker-a', 1)
            effect1 = m.state.data['pending'][qid]['effect_id']
            res = m.record_receipt({'effect_id': effect1, 'owner': 'worker-a', 'generation': 1,
                                    'attempt': 1, 'stage': 'resolved', 'observed_at': 't1'})
            self.assertTrue(res['accepted'])
            n.terminal_messages = [{**msg('q', 1, 'Need approval for Y'), 'to_handle': 't'}]
            m.tick()  # new SHA on the same question
            effect2 = m.state.data['pending'][qid]['effect_id']
            self.assertNotEqual(effect1, effect2)
            self.assertEqual(m.state.data['pending'][qid]['stage'], 'detected')
            res = m.record_receipt({'effect_id': effect1, 'owner': 'worker-a', 'generation': 1,
                                    'attempt': 1, 'stage': 'resolved', 'observed_at': 't1'})
            self.assertFalse(res['accepted'])  # replayed old line: cannot close the new SHA
            self.assertEqual(res['reason'], 'unknown_effect')  # E1 is no longer the pending effect
            self.assertEqual(m.state.data['pending'][qid]['stage'], 'detected')
            m2 = Monitor(cfg(), d, n)  # restart/replay of old log lines
            entry = m2.state.data['pending'][qid]
            self.assertEqual(entry['effect_id'], effect2)  # wait is still open on the new SHA
            self.assertEqual(entry['stage'], 'detected')
            self.assertEqual(m2.tick()['events'], [])


class fixture_08(unittest.TestCase):
    """After a reconnect the actual reaction is not duplicated."""

    def test_reconnect_no_duplicate_reaction(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n)
            m.enqueue(qid, 'worker-a', 1)
            effect = m.state.data['pending'][qid]['effect_id']
            m2 = Monitor(cfg(), d, n)  # reconnect: same state recovered from the journal
            r = m2.tick()  # the same message is still in the window
            self.assertEqual(r['events'], [])  # no duplicate detection
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)
            m2.redeliver(qid)
            self.assertEqual(m2.state.data['pending'][qid]['effect_id'], effect)  # same action identity
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)


class fixture_09(unittest.TestCase):
    """A review invocation with a failed start differs from review_running; an almost
    matching malformed acceptance gives an explicit blocker."""

    def test_review_markers_and_malformed_receipt_rejected_explicitly(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n)
            m.enqueue(qid, 'worker-a', 1)
            m.record_review(qid, 'invoked')
            m.mark_launch_failed(qid)  # start failed
            entry = m.state.data['pending'][qid]
            self.assertIn('review_invoked_at', entry['timestamps'])
            self.assertIn('launch_failed_at', entry['timestamps'])
            self.assertNotIn('review_running_at', entry['timestamps'])  # never ran
            self.assertEqual(entry['stage'], 'enqueued')  # failed start is not consumed
            self.assertEqual(entry['launch_failures'], 1)
            m.record_review(qid, 'running')
            entry = m.state.data['pending'][qid]
            # Distinct markers: invoked stays recorded, running appears separately,
            # neither touches the stage. (utc() has second resolution; equality of
            # wall-clock values within one second is legitimate.)
            self.assertIn('review_invoked_at', entry['timestamps'])
            self.assertIn('review_running_at', entry['timestamps'])
            self.assertEqual(entry['stage'], 'enqueued')
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n)
            effect = m.state.data['pending'][qid]['effect_id']
            res = m.record_receipt({'effect_id': effect, 'owner': 'w', 'attempt': 0, 'stage': 'resolved'})
            self.assertFalse(res['accepted'])  # missing generation: explicit, not silent
            self.assertEqual(res['reason'], 'receipt_missing_generation')
            m.enqueue(qid, 'w', 1)  # bind the route, then a malformed stage arrives
            with self.assertRaises(ValueError):  # unknown stage: explicit blocker
                m.record_receipt({'effect_id': m.state.data['pending'][qid]['effect_id'],
                                  'owner': 'w', 'generation': 1, 'attempt': 1,
                                  'stage': 'half_resolved'})


class fixture_10(unittest.TestCase):
    """Until an approved E2E the transport stays stub/disabled: no real send, no ACK,
    no paid Jev, no new source permissions; the outbox stores no raw terminal text."""

    def test_transport_disabled_and_outbox_minimal(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            m, n, qid = question(d, n)
            self.assertIsInstance(m.transport, StubTransport)
            self.assertFalse(m.transport.enabled)
            entry = m.state.data['pending'][qid]
            self.assertEqual(m.transport.send(entry)['reason'], 'transport_disabled')
            self.assertEqual(m.transport.send(entry)['sent'], False)
            enabled = StubTransport({'transport': {}})
            enabled.enabled = True  # even a flipped stub has no real send
            with self.assertRaises(RuntimeError):
                enabled.send(entry)
            r = m.tick()
            self.assertEqual(r['jev_calls'], 0)
            self.assertNotIn('excerpt', entry)
            self.assertNotIn('text', entry)
            self.assertNotIn('body', entry)  # no raw terminal content in the outbox


if __name__ == '__main__':
    unittest.main()
