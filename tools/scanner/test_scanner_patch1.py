"""scanner-patch1 tests: durable attention outbox, honest timestamps, bounded catch-up.

Groups (SCANNER-NEXT-PLAN §1–§2 + SCANNER-PATCH1-ADDENDUM):
  A. one substantive-fact fingerprint (edge case: same id/subject, changed body)
  B. atomic event + pending attention + checkpoint, crash recovery
  C. outbox stages, receipts, same-effect reconciliation, stale receipts
  D. bounded catch-up, backoff, explicit unknowns
Control mutations G2 are run manually against groups A/B/C (see DRAFT_READY).
"""
import json
import tempfile
import time
import unittest
from pathlib import Path

import fcntl
import subprocess
import sys

from unittest.mock import patch

from scanner_v31 import (BudgetExhausted, MAX_OUTPUT, Monitor, cursor_key, fact_fingerprint,
                         inject_synthetic, resolve_deadline)
from outbox import (advance, apply_receipt, bind_owner, mark_launch_failed,
                    new_entry, record_review, redeliver, update_effect)
from test_scanner_v31_frames import Native
from test_scanner_v31 import DualNative


def cfg(**over):
    base = {'inbox_handles': ['t'], 'run_bindings': {'t': {'run_id': 'run_test', 'generation': 1}},
            'own_sender': 'dot', 'runtime_id': 'r'}
    base.update(over)
    return base


def msg(id, sequence, body='', sender='t', type='question', to='run:run_test'):
    return {'id': id, 'sequence': sequence, 'from_handle': sender, 'to_handle': to,
            'type': type, 'body': body, 'created_at': '2026-10-13T16:00:00Z'}


def rows(path):
    path = Path(path)
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def session(report, handle='t'):
    return [s for s in report['sessions'] if s.get('handle') == handle][0]


class FingerprintTests(unittest.TestCase):
    def test_fact_fingerprint_ignores_read_and_delivery_fields(self):
        base = {'id': 'q', 'type': 'question', 'subject': 's', 'body': 'b'}
        self.assertEqual(fact_fingerprint(base), fact_fingerprint({**base, 'read': 1, 'delivery_contract': 'other-transport'}))
        self.assertNotEqual(fact_fingerprint(base), fact_fingerprint({**base, 'body': 'changed'}))

    def test_same_id_changed_body_updates_pending_not_duplicated(self):
        # Addendum edge case, synthetic: same message id + subject, changed body,
        # empty terminal delta -> new effect on the SAME pending question; an
        # identical wait afterwards does not duplicate. Not a real-loss proof.
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval for X'), 'to_handle': 't'}]
            self.assertEqual(len(m.tick()['events']), 1)
            n.terminal_messages = [{**msg('q', 1, 'Need approval for Y'), 'to_handle': 't'}]
            r2 = m.tick()
            self.assertEqual(len(r2['events']), 1)  # inbox delta yields the new fact
            alerts = rows(Path(d) / 'attention.jsonl')
            self.assertEqual(len(alerts), 2)
            self.assertNotEqual(alerts[0]['alert_id'], alerts[1]['alert_id'])  # new effect id
            self.assertEqual(alerts[0]['question_id'], alerts[1]['question_id'])  # same question
            pending = m.state.data['pending']
            self.assertEqual(len(pending), 1)
            entry = list(pending.values())[0]
            self.assertEqual(entry['effect_id'], alerts[1]['alert_id'])
            self.assertEqual(entry['effects'], 2)
            r3 = m.tick()  # identical fact again
            self.assertEqual(r3['events'], [])
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 2)

    def test_new_question_id_same_text_is_new_question(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q1', 1, 'Need approval'), 'to_handle': 't'}]
            m.tick()
            n.terminal_messages = [{**msg('q2', 2, 'Need approval'), 'to_handle': 't'}]
            m.tick()
            alerts = rows(Path(d) / 'attention.jsonl')
            self.assertEqual(len(alerts), 2)
            self.assertNotEqual(alerts[0]['question_id'], alerts[1]['question_id'])
            self.assertEqual(len(m.state.data['pending']), 2)


class AtomicCommitTests(unittest.TestCase):
    def test_two_crashes_before_checkpoint_preserve_latest_commit(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative()
            native_call = n.call
            cursor = '1'
            def call(cmd, flags=()):
                result, elapsed = native_call(cmd, flags)
                if cmd == ('terminal', 'read'):
                    result['result']['terminal'].update(nextCursor=cursor, latestCursor=cursor)
                return result, elapsed
            n.call = call
            m = Monitor(cfg(), d, n); m.tick()
            for cursor, body in [('2', 'Need approval for X'), ('3', 'Need approval for Y')]:
                n.terminal_messages = [{**msg('q', 1, body), 'to_handle': 't'}]
                with patch.object(m.state, 'save', side_effect=RuntimeError('crash_before_checkpoint')):
                    with self.assertRaisesRegex(RuntimeError, 'crash_before_checkpoint'):
                        m.tick()
                m = Monitor(cfg(), d, n)
            events = rows(Path(d) / 'events.jsonl')
            self.assertEqual([e['checkpoint']['seq'] for e in events], [1, 2])
            self.assertEqual([tx['event']['checkpoint']['seq'] for tx in rows(Path(d) / 'facts.jsonl')], [1, 2])
            self.assertEqual(m.state.data['checkpoint_seq'], 2)
            key = cursor_key('r', {'handle': 't', 'incarnationId': 'i'})
            self.assertEqual(m.state.data['sources'][key]['cursor'], '3')
            for box_key, box in events[-1]['checkpoint']['inboxes'].items():
                self.assertEqual(m.state.data['inboxes'][box_key], box)
            alerts = rows(Path(d) / 'attention.jsonl')
            self.assertEqual(len(alerts), 2)
            qid = alerts[-1]['question_id']
            self.assertEqual(alerts[0]['question_id'], qid)
            self.assertNotEqual(alerts[0]['alert_id'], alerts[-1]['alert_id'])
            self.assertEqual(set(m.state.data['pending']), {qid})
            self.assertEqual(m.state.data['pending'][qid]['effect_id'], alerts[-1]['alert_id'])
            self.assertEqual(m.state.data['pending'][qid]['effects'], 2)
            for _ in range(2):
                self.assertEqual(m.tick()['events'], [])
                m = Monitor(cfg(), d, n)
                self.assertEqual(m.state.data['checkpoint_seq'], 2)
                self.assertEqual(m.state.data['sources'][key]['cursor'], '3')
                self.assertEqual(set(m.state.data['pending']), {qid})
                self.assertEqual(m.state.data['pending'][qid]['effect_id'], alerts[-1]['alert_id'])
                self.assertEqual(len(rows(Path(d) / 'facts.jsonl')), 2)
                self.assertEqual(rows(Path(d) / 'events.jsonl'), events)
                self.assertEqual(rows(Path(d) / 'attention.jsonl'), alerts)

    def test_crash_before_checkpoint_no_loss_no_dup(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval'), 'to_handle': 't'}]
            def boom():
                raise RuntimeError('crash_before_checkpoint')
            m.state.save = boom
            with self.assertRaises(RuntimeError):
                m.tick()
            m.state.save = m.state.save  # instance attribute shadow only
            m2 = Monitor(cfg(), d, n)  # restart: recover from durable logs
            r = m2.tick()
            self.assertEqual(len(rows(Path(d) / 'events.jsonl')), 1)
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)
            self.assertEqual(r['events'], [])  # no duplicate after restart
            key = cursor_key('r', {'handle': 't', 'incarnationId': 'i'})
            self.assertEqual(m2.state.data['sources'][key]['cursor'], '1')  # checkpoint recovered
            self.assertIn('q', m2.state.data['inboxes'][list(m2.state.data['inboxes'])[0]]['seen'])

    def test_crash_between_event_and_attention_recovers_pending(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval'), 'to_handle': 't'}]
            def boom(row):
                raise RuntimeError('crash_before_attention')
            m.attention.emit = boom
            with self.assertRaises(RuntimeError):
                m.tick()
            self.assertEqual(len(rows(Path(d) / 'events.jsonl')), 1)
            self.assertEqual(rows(Path(d) / 'attention.jsonl'), [])
            m2 = Monitor(cfg(), d, n)  # recovery synthesizes the missing attention row
            alerts = rows(Path(d) / 'attention.jsonl')
            self.assertEqual(len(alerts), 1)
            self.assertIn(alerts[0]['question_id'], m2.state.data['pending'])
            self.assertEqual(m2.tick()['events'], [])

    def test_restart_restores_pending_no_duplicate_alerts(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval'), 'to_handle': 't'}]
            m.tick()
            alerts = rows(Path(d) / 'attention.jsonl')
            self.assertEqual(len(alerts), 1)
            m2 = Monitor(cfg(), d, n)
            self.assertEqual(len(m2.state.data['pending']), 1)
            entry = list(m2.state.data['pending'].values())[0]
            self.assertEqual(entry['effect_id'], alerts[0]['alert_id'])
            self.assertEqual(m2.tick()['events'], [])
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)


class OutboxStageTests(unittest.TestCase):
    def test_redelivery_keeps_same_effect(self):
        e = new_entry('Q', 'E1', 'question', 't', 't0')
        e = bind_owner(e, 'worker', 1); e['attempts'] = 1
        e, _ = advance(e, 'enqueued', 't1')
        r = redeliver(e)  # crash after send / lost receipt: TRANSPORT retry
        self.assertEqual(r['effect_id'], 'E1')  # same effect, never a new one
        self.assertEqual(r['attempts'], 1)  # logical task attempt unchanged (P1.6)
        self.assertEqual(r['transport_retries'], 1)  # only the retry counter grows
        self.assertEqual(r['stage'], 'enqueued')

    def test_new_effect_fresh_timestamps_old_in_history(self):
        e = new_entry('Q', 'E1', 'question', 't', 't0')
        e, _ = advance(e, 'consumed', 't1')
        e = record_review(e, 'invoked', 't1.5')
        e = update_effect(e, 'E2', 't2')
        self.assertEqual(e['effect_id'], 'E2')
        self.assertEqual(e['stage'], 'detected')
        self.assertEqual(list(e['timestamps']), ['detected_at'])  # later stages empty
        self.assertNotIn('consumed_at', e['timestamps'])
        self.assertNotIn('resolved_at', e['timestamps'])  # P1.5: never leak E1 times
        hist = e['history']
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]['effect_id'], 'E1')
        self.assertEqual(hist[0]['stage'], 'consumed')
        self.assertEqual(hist[0]['timestamps']['consumed_at'], 't1')  # old times preserved in history

    def test_second_update_accumulates_history(self):
        e = new_entry('Q', 'E1', 'question', 't', 't0')
        e = update_effect(e, 'E2', 't1')
        e = update_effect(e, 'E3', 't2')
        self.assertEqual([h['effect_id'] for h in e['history']], ['E1', 'E2'])
        self.assertEqual(e['effects'], 3)
        self.assertEqual(list(e['timestamps']), ['detected_at'])

    def test_full_lifecycle_timestamps_via_receipts(self):
        e = new_entry('Q', 'E1', 'question', 't', 't0')
        e = bind_owner(e, 'worker', 1); e['attempts'] = 1
        for stage in ('enqueued', 'input_accepted', 'consumed', 'first_real_action', 'resolved'):
            e, res = apply_receipt(e, {'effect_id': 'E1', 'owner': 'worker', 'generation': 1,
                                       'attempt': 1, 'stage': stage, 'observed_at': 't.' + stage})
            self.assertTrue(res['accepted'], stage)
        for key in ('detected_at', 'enqueued_at', 'input_accepted_at', 'consumed_at',
                    'first_real_action_at', 'resolved_at'):
            self.assertIn(key, e['timestamps'])
        self.assertEqual(e['stage'], 'resolved')

    def test_out_of_order_receipts_idempotent(self):
        e = new_entry('Q', 'E1', 'question', 't', 't0')
        e = bind_owner(e, 'worker', 1); e['attempts'] = 1
        e, res = apply_receipt(e, {'effect_id': 'E1', 'owner': 'worker', 'generation': 1,
                                   'attempt': 1, 'stage': 'consumed', 'observed_at': 't1'})
        self.assertTrue(res['accepted'])
        consumed_at = e['timestamps']['consumed_at']
        e, res = apply_receipt(e, {'effect_id': 'E1', 'owner': 'worker', 'generation': 1,
                                   'attempt': 1, 'stage': 'enqueued', 'observed_at': 't2'})
        self.assertTrue(res['accepted'])  # valid receipt, but out of order
        self.assertFalse(res['changed'])
        self.assertEqual(e['stage'], 'consumed')
        self.assertEqual(e['timestamps']['consumed_at'], consumed_at)
        e, changed = advance(e, 'consumed', 't3')  # equal stage: timestamp kept
        self.assertFalse(changed)
        self.assertEqual(e['timestamps']['consumed_at'], consumed_at)

    def test_stale_receipts_rejected_per_dimension(self):
        e = new_entry('Q', 'E2', 'question', 't', 't0')
        e = bind_owner(e, 'worker', 7); e['attempts'] = 2
        cases = (
            ({'effect_id': 'E1', 'owner': 'worker', 'generation': 7, 'attempt': 2, 'stage': 'resolved'}, 'stale_receipt_other_effect'),
            ({'effect_id': 'E2', 'owner': 'other', 'generation': 7, 'attempt': 2, 'stage': 'resolved'}, 'stale_receipt_other_owner'),
            ({'effect_id': 'E2', 'owner': 'worker', 'generation': 8, 'attempt': 2, 'stage': 'resolved'}, 'stale_receipt_other_generation'),
            ({'effect_id': 'E2', 'owner': 'worker', 'generation': 7, 'attempt': 1, 'stage': 'resolved'}, 'stale_receipt_other_attempt'),
        )
        for receipt, reason in cases:
            _, res = apply_receipt(e, receipt)
            self.assertFalse(res['accepted'], receipt)
            self.assertEqual(res['reason'], reason)
        self.assertEqual(e['stage'], 'detected')

    def test_review_markers_distinct_and_launch_failed_is_not_stage(self):
        e = new_entry('Q', 'E1', 'question', 't', 't0')
        e = bind_owner(e, 'worker', 1); e['attempts'] = 1
        e, _ = advance(e, 'enqueued', 't1')
        e = record_review(e, 'invoked', 't2')
        e = record_review(e, 'running', 't3')
        self.assertIn('review_invoked_at', e['timestamps'])
        self.assertIn('review_running_at', e['timestamps'])
        self.assertNotEqual(e['timestamps']['review_invoked_at'], e['timestamps']['review_running_at'])
        e = mark_launch_failed(e, 't4')
        self.assertEqual(e['stage'], 'enqueued')  # launch failure is not consumed/resolved
        self.assertNotIn('consumed_at', e['timestamps'])
        self.assertNotIn('resolved_at', e['timestamps'])
        self.assertEqual(e['launch_failures'], 1)
        e = record_review(e, 'invoked', 't5')  # idempotent
        self.assertEqual(e['timestamps']['review_invoked_at'], 't2')


class MonitorOutboxTests(unittest.TestCase):
    def test_lost_receipt_redelivers_same_effect_and_stale_receipt_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval'), 'to_handle': 't'}]
            m.tick()
            qid = list(m.state.data['pending'])[0]
            m.enqueue(qid, 'worker-a', 3)  # the send: logical task attempt 1
            entry = m.state.data['pending'][qid]
            self.assertEqual(entry['stage'], 'enqueued')
            self.assertEqual(entry['attempts'], 1)
            effect = entry['effect_id']
            m.redeliver(qid)  # send happened, receipt lost: TRANSPORT retry, same task
            entry = m.state.data['pending'][qid]
            self.assertEqual(entry['effect_id'], effect)
            self.assertEqual(entry['attempts'], 1)  # logical attempt unchanged (P1.6)
            self.assertEqual(entry['transport_retries'], 1)
            res = m.record_receipt({'effect_id': effect, 'owner': 'worker-a', 'generation': 3,
                                    'attempt': 1, 'stage': 'consumed', 'observed_at': 't9'})
            self.assertTrue(res['accepted'])  # late receipt of the SAME logical attempt
            self.assertEqual(m.state.data['pending'][qid]['stage'], 'consumed')
            self.assertEqual(m.state.data['pending'][qid]['timestamps']['consumed_at'], 't9')

    def test_new_question_same_text_not_closed_by_old_receipt(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q1', 1, 'Need approval'), 'to_handle': 't'}]
            m.tick()
            qid1 = list(m.state.data['pending'])[0]
            m.enqueue(qid1, 'worker-a', 1)
            effect1 = m.state.data['pending'][qid1]['effect_id']
            n.terminal_messages = [{**msg('q2', 2, 'Need approval'), 'to_handle': 't'}]
            m.tick()
            self.assertEqual(len(m.state.data['pending']), 2)
            qid2 = [q for q in m.state.data['pending'] if q != qid1][0]
            effect2 = m.state.data['pending'][qid2]['effect_id']
            self.assertNotEqual(effect1, effect2)
            res = m.record_receipt({'effect_id': effect1, 'owner': 'worker-a', 'generation': 1,
                                    'attempt': 1, 'stage': 'resolved', 'observed_at': 't1'})
            self.assertTrue(res['accepted'])
            self.assertEqual(res['question_id'], qid1)
            self.assertEqual(m.state.data['pending'][qid2]['stage'], 'detected')  # untouched

    def test_owner_or_generation_change_rejects_old_receipts(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval'), 'to_handle': 't'}]
            m.tick()
            qid = list(m.state.data['pending'])[0]
            m.enqueue(qid, 'worker-old', 1)
            effect = m.state.data['pending'][qid]['effect_id']
            m.enqueue(qid, 'worker-new', 2)  # owner/generation changed, attempt reset
            entry = m.state.data['pending'][qid]
            self.assertEqual(entry['attempts'], 2)
            res = m.record_receipt({'effect_id': effect, 'owner': 'worker-old', 'generation': 2,
                                    'attempt': 2, 'stage': 'resolved'})
            self.assertEqual(res['reason'], 'stale_receipt_other_owner')
            res = m.record_receipt({'effect_id': effect, 'owner': 'worker-new', 'generation': 1,
                                    'attempt': 2, 'stage': 'resolved'})
            self.assertEqual(res['reason'], 'stale_receipt_other_generation')
            res = m.record_receipt({'effect_id': effect, 'owner': 'worker-new', 'generation': 2,
                                    'attempt': 2, 'stage': 'resolved', 'observed_at': 't1'})
            self.assertTrue(res['accepted'])
            self.assertEqual(m.state.data['pending'][qid]['stage'], 'resolved')


class FloodNative:
    """Backlog stream: first read anchors at retained latest (no backlog);
    new pages arriving later (grow) create a bounded catch-up backlog."""

    def __init__(self, pages=10, lines=50, handles=('t',), stuck=False):
        self.pages = pages; self.lines = lines; self.handles = list(handles)
        self.stuck = stuck; self.reads = []

    def grow(self, count):
        self.pages += count

    def call(self, cmd, flags=(), timeout=8):
        if cmd == ('terminal', 'list'):
            return {'result': {'terminals': [{'handle': h, 'incarnationId': 'i' + h, 'connected': True,
                                              'tabId': h, 'leafId': h} for h in self.handles],
                               'totalCount': len(self.handles), 'truncated': False,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}, 1
        if cmd == ('terminal', 'show'):
            h = flags[1]
            return {'result': {'terminal': {'handle': h, 'incarnationId': 'i' + h, 'connected': True}}}, 1
        if cmd == ('terminal', 'read'):
            h = flags[flags.index('--terminal') + 1]
            cur = flags[flags.index('--cursor') + 1] if '--cursor' in flags else None
            limit = int(flags[flags.index('--limit') + 1])
            self.reads.append((h, cur, limit))
            page = int(cur) if cur is not None else self.pages  # anchor at latest
            nxt = str(page) if self.stuck else str(min(page + 1, self.pages))
            latest = str(self.pages + 100) if self.stuck else str(self.pages)
            tail = ['%s page%s line%s' % (h, page, i) for i in range(min(limit, self.lines))]
            return {'result': {'terminal': {'tail': tail, 'source': 'stream', 'nextCursor': nxt,
                                            'oldestCursor': '0', 'latestCursor': latest,
                                            'limited': nxt != latest}}}, 1
        if cmd == ('worktree', 'ps'):
            return {'result': {'worktrees': [], 'totalCount': 0, 'truncated': False,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}, 1
        raise ValueError(cmd)


class CatchupTests(unittest.TestCase):
    def test_bounded_pages_per_tick(self):
        with tempfile.TemporaryDirectory() as d:
            n = FloodNative(pages=2, lines=50)
            m = Monitor(cfg(catchup_max_pages_per_tick=2), d, n)
            m.tick()  # baseline anchors at latest
            n.grow(2)  # flood: two new pages while we were away
            r = m.tick()
            reads = [x for x in n.reads if x[2] == 1000]  # catch-up pages read with page_lines
            self.assertEqual(len(reads), 1)
            self.assertEqual(reads[0][1], '3')
            key = cursor_key('r', {'handle': 't', 'incarnationId': 'it'})
            self.assertEqual(m.state.data['sources'][key]['cursor'], '4')  # drained to latest
            s = session(r)
            self.assertEqual(s['catchup_pages'], 1)
            self.assertNotIn('backlog_pending', s['gaps'])

    def test_page_cap_marks_explicit_gap(self):
        with tempfile.TemporaryDirectory() as d:
            n = FloodNative(pages=2, lines=50)
            m = Monitor(cfg(catchup_max_pages_per_tick=2), d, n)
            m.tick()
            n.grow(4)  # more than the per-source cap
            r = m.tick()
            s = session(r)
            self.assertIn('catchup_page_cap_reached', s['gaps'])
            self.assertIn('backlog_pending', s['gaps'])  # honest: not fully drained
            self.assertEqual(s['catchup_pages'], 2)

    def test_round_robin_fairness_between_sources(self):
        # P1.4: the page cap is GLOBAL per tick (default 4): two sources alternate
        # and together never exceed the shared budget.
        with tempfile.TemporaryDirectory() as d:
            n = FloodNative(pages=2, lines=50, handles=('t1', 't2'))
            m = Monitor(cfg(), d, n)
            m.tick()
            n.grow(10)  # big backlog on both sources
            r = m.tick()
            catchup_reads = [x for x in n.reads if x[2] == 1000]
            self.assertEqual([h for h, _, _ in catchup_reads], ['t1', 't2', 't1', 't2'])  # alternates
            self.assertEqual(len(catchup_reads), 4)  # the shared per-tick cap
            for h in ('t1', 't2'):
                s = session(r, h)
                self.assertIn('catchup_page_cap_reached', s['gaps'])  # honest: not fully drained
                self.assertIn('backlog_pending', s['gaps'])

    def test_byte_budget_stops_catchup(self):
        with tempfile.TemporaryDirectory() as d:
            n = FloodNative(pages=2, lines=200)
            m = Monitor(cfg(catchup_max_bytes=10), d, n)
            m.tick()
            n.grow(4)
            r = m.tick()
            self.assertEqual(len([x for x in n.reads if x[2] == 1000]), 1)  # one page then stop
            self.assertIn('catchup_budget_exhausted', session(r)['gaps'])
            key = cursor_key('r', {'handle': 't', 'incarnationId': 'it'})
            self.assertNotEqual(m.state.data['sources'][key].get('cursor'), '5')  # did not skip the unread page

    def test_oversized_page_not_accepted_cursor_not_advanced(self):
        # P1.4: a page larger than the remaining byte budget is NOT accepted and
        # the cursor never passes it (reviewer repro bytes_cap).
        with tempfile.TemporaryDirectory() as d:
            n = FloodNative(pages=2, lines=200)
            m = Monitor(cfg(catchup_max_bytes=10), d, n)
            m.tick(); n.grow(4)
            result = {'handle': 't', 'cursor': '3', 'coverage': 'read', 'gaps': ['backlog_pending'], 'text': '', 'incarnation': 'it'}
            m.catchup([result])
            self.assertEqual(result['cursor'], '3')  # oversized page: cursor stays before it
            self.assertIn('catchup_page_over_byte_budget', result['gaps'])

    def test_global_page_cap_across_sources(self):
        # P1.4: two sources must never read 2x the per-tick page budget
        # (reviewer repro pages).
        with tempfile.TemporaryDirectory() as d:
            n = FloodNative(pages=2, lines=50, handles=('t1', 't2'))
            m = Monitor(cfg(), d, n)
            m.tick(); n.grow(10)
            m.tick()
            count = len([x for x in n.reads if x[2] == 1000])
            self.assertLessEqual(count, 4)  # the shared per-tick cap

    def test_catchup_deadline_from_tick_start(self):
        # Virtual time: collection consumes the whole shared tick deadline before
        # its identity check. Catch-up must get no fresh time or read permission.
        with tempfile.TemporaryDirectory() as d:
            clock = [100.0]
            class DeadlineNative(FloodNative):
                expire = False
                def call(self, cmd, flags=(), timeout=8):
                    result = super().call(cmd, flags, timeout)
                    if self.expire and cmd == ('terminal', 'read'):
                        clock[0] += 2.0
                    return result
            n = DeadlineNative(pages=2, lines=10)
            m = Monitor(cfg(tick_cap_seconds=1, catchup_max_seconds=60), d, n)
            m.tick(); n.grow(4); n.expire = True
            old_cursor = next(iter(m.state.data['sources'].values()))['cursor']
            with patch('scanner_v31.time.monotonic', side_effect=lambda: clock[0]):
                r = m.tick()
            self.assertEqual([x for x in n.reads if x[2] == 1000], [])
            self.assertIn('tick_budget_exhausted', session(r)['gaps'])
            self.assertEqual(session(r)['content_coverage'], 'unknown')
            self.assertEqual(next(iter(m.state.data['sources'].values()))['cursor'], old_cursor)

    def test_read_page_timeout_bounded_by_remaining_budget(self):
        # P1.4: read_page/native show run on a timeout <= the remaining budget,
        # never the default 8 s.
        with tempfile.TemporaryDirectory() as d:
            recorded = []
            class TimeoutsNative(FloodNative):
                def call(self, cmd, flags=(), timeout=8):
                    if cmd == ('terminal', 'read') and '--cursor' in flags:
                        recorded.append(timeout)
                    return super().call(cmd, flags, timeout)
            n = TimeoutsNative(pages=2, lines=10)
            m = Monitor(cfg(catchup_max_seconds=6), d, n)
            m.tick()
            m.catchup([{'handle': 't', 'cursor': '2', 'coverage': 'read', 'gaps': ['backlog_pending'], 'text': '', 'incarnation': 'it'}])
            self.assertTrue(recorded)
            self.assertTrue(all(0 < t <= 6 for t in recorded))

    def test_read_cap_counts_attempts_not_acceptances(self):
        # B5: rejected (oversized) reads also consume the shared per-tick read cap
        # (reviewer repro read_page_cap).
        with tempfile.TemporaryDirectory() as d:
            m = Monitor(cfg(catchup_max_bytes=1), d, DualNative()); calls = []
            def read_page(handle, cursor, lines, timeout=8):
                calls.append(handle); return 'oversized', '4', []
            m.read_page = read_page
            results = [{'handle': 't%d' % i, 'cursor': '3', 'coverage': 'read',
                        'gaps': ['backlog_pending'], 'text': ''} for i in range(6)]
            m.catchup(results)
            self.assertEqual(len(calls), 4)  # the shared read cap, not 6
            for r in results[:4]:
                self.assertIn('catchup_page_over_byte_budget', r['gaps'])
            for r in results[4:]:
                self.assertIn('catchup_page_cap_reached', r['gaps'])

    def test_timeout_never_exceeds_remaining_budget(self):
        # B4: with 0.1 s left the timeout is 0.1 s — no 0.5 s floor
        # (reviewer repro timeout_floor).
        with tempfile.TemporaryDirectory() as d:
            m = Monitor(cfg(catchup_max_seconds=6), d, DualNative())
            calls = []
            def read_page(handle, cursor, lines, timeout=8):
                calls.append(timeout); return '', cursor, []
            m.read_page = read_page
            with patch('scanner_v31.time.monotonic', return_value=100.0):
                m.catchup([{'handle': 't', 'cursor': '3', 'coverage': 'read',
                            'gaps': ['backlog_pending'], 'text': ''}], tick_deadline=100.1)
            self.assertTrue(calls)
            self.assertLessEqual(calls[0], 0.1 + 1e-9)

    def test_no_extra_native_show_after_budget_expired(self):
        # An expired page cannot be accepted without its identity verification.
        with tempfile.TemporaryDirectory() as d:
            class SlowRead(FloodNative):
                def __init__(self):
                    super().__init__(pages=4, lines=10); self.shows = 0
                def call(self, cmd, flags=(), timeout=8):
                    if cmd == ('terminal', 'read'): time.sleep(0.15)
                    if cmd == ('terminal', 'show'): self.shows += 1
                    return super().call(cmd, flags, timeout)
            n = SlowRead()
            m = Monitor(cfg(catchup_max_seconds=0.1), d, n)
            result = {'handle': 't', 'cursor': '2', 'coverage': 'read',
                      'gaps': ['backlog_pending'], 'text': '', 'incarnation': 'it'}
            m.catchup([result], tick_deadline=time.monotonic() + 0.1)
            self.assertEqual(result['cursor'], '2')  # unverified page remains unread
            self.assertEqual(result['text'], '')
            self.assertIn('catchup_budget_exhausted', result['gaps'])
            self.assertEqual(n.shows, 0)  # expired budget: no extra native show

    def test_expired_native_deadline_never_calls_adapter(self):
        with tempfile.TemporaryDirectory() as d:
            m = Monitor(cfg(), d, DualNative())
            calls = []
            m.native.call = lambda *a, **kw: calls.append(a)
            with patch('scanner_v31.time.monotonic', return_value=100.0):
                with self.assertRaises(BudgetExhausted):
                    m._native_call(('terminal', 'show'), deadline=99.0)
            self.assertEqual(calls, [])

    def test_whole_tick_deadline_stops_collect_and_metadata(self):
        # B6: the shared tick deadline stops metadata and collect reads; unverified
        # sources stay explicit unknown with untouched cursors
        # (reviewer repro whole_tick_cap, scaled offline).
        with tempfile.TemporaryDirectory() as d:
            class SlowFlood(FloodNative):
                def call(self, cmd, flags=(), timeout=8):
                    time.sleep(0.01)
                    return super().call(cmd, flags, timeout)
            handles = tuple('t%d' % i for i in range(6))
            n = SlowFlood(pages=2, lines=5, handles=handles)
            m = Monitor(cfg(inbox_handles=[], tick_cap_seconds=0.03), d, n)
            r = m.tick()
            self.assertLess(r['runtime_ms'], 150)  # serial reads would be ~0.5 s
            for h in handles:
                s = session(r, h)
                self.assertIn('tick_budget_exhausted', s['gaps'])
                self.assertEqual(s['content_coverage'], 'unknown')

    def test_no_progress_stops_catchup(self):
        with tempfile.TemporaryDirectory() as d:
            n = FloodNative(pages=5, lines=10, stuck=True)
            m = Monitor(cfg(), d, n)
            m.tick()  # first tick already discovers the stuck cursor
            before = len(n.reads)
            r = m.tick()
            attempts = [x for x in n.reads[before:] if x[2] == 1000]
            self.assertEqual(attempts, [('t', '5', 1000)])  # one no-progress attempt, then stop — no loop
            self.assertIn('catchup_no_progress', session(r)['gaps'])
            self.assertEqual(session(r).get('catchup_pages', 0), 0)

    def test_tick_time_cap_aborts_catchup(self):
        with tempfile.TemporaryDirectory() as d:
            n = FloodNative(pages=2, lines=10)
            m = Monitor(cfg(), d, n)
            m.tick()
            n.grow(4)
            # Budget runs out right after the inventory, not before it: a 0.1 ms cap
            # under CI load expired before 'terminal list' and dropped the session.
            m.config['tick_cap_seconds'] = 1.0
            original = n.call
            def slow_inventory(cmd, flags=(), timeout=8):
                data, ms = original(cmd, flags, timeout)
                if cmd == ('worktree', 'ps'):
                    time.sleep(1.1)
                return data, ms
            n.call = slow_inventory
            r = m.tick()
            self.assertIn('tick_budget_exhausted', session(r)['gaps'])  # B6: aborted before catch-up


class ExplicitUnknownTests(unittest.TestCase):
    def test_retention_gap_midstream_is_unknown_not_classified(self):
        with tempfile.TemporaryDirectory() as d:
            n = FloodNative(pages=50, lines=5)
            m = Monitor(cfg(), d, n)
            m.tick()
            key = cursor_key('r', {'handle': 't', 'incarnationId': 'it'})
            # A new incarnation anchor pretends old content is gone: oldestCursor jumps.
            original = n.call
            def with_gap(cmd, flags=(), timeout=8):
                data, ms = original(cmd, flags, timeout)
                if cmd == ('terminal', 'read'):
                    data['result']['terminal']['oldestCursor'] = '60'  # newer than the stored cursor '50'
                return data, ms
            n.call = with_gap
            r = m.tick()
            s = session(r, 't')
            self.assertEqual(s['state'], 'unknown')
            self.assertIsNone(s['attention'])
            self.assertEqual(s['retention_window'], 'unknown')
            self.assertIn('retention_gap', s['gaps'])

    def test_permission_excluded_is_explicit_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            m = Monitor(cfg(exclude_handles=['t']), d, Native())
            r = m.tick()
            s = session(r)
            self.assertEqual(s['state'], 'unknown')
            self.assertEqual(s['content_coverage'], 'excluded_handle')


class FlakyNative(Native):
    def __init__(self):
        super().__init__(); self.reads = 0; self.fail = True

    def call(self, cmd, flags=()):
        if cmd == ('terminal', 'read'):
            if self.fail:
                raise ValueError('read_boom')
            self.reads += 1
        return super().call(cmd, flags)


class BackoffTests(unittest.TestCase):
    def test_read_error_backs_off_as_explicit_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            n = FlakyNative()
            m = Monitor(cfg(backoff_base_seconds=30), d, n)
            r1 = m.tick()
            key = cursor_key('r', {'handle': 't', 'incarnationId': 'i'})
            self.assertGreater(m.state.data['sources'][key]['backoff_until'], time.time())
            s1 = session(r1)
            self.assertEqual(s1['state'], 'unknown')
            self.assertEqual(s1['content_coverage'], 'unknown')
            n.fail = False
            r2 = m.tick()  # backoff active: source skipped, explicit unknown
            self.assertEqual(n.reads, 0)
            s2 = session(r2)
            self.assertEqual(s2['content_coverage'], 'backoff')
            self.assertEqual(s2['state'], 'unknown')
            m.state.data['sources'][key]['backoff_until'] = 0
            m.tick()
            self.assertEqual(n.reads, 1)  # resumes after backoff
            self.assertEqual(m.state.data['sources'][key]['error_count'], 0)


class CheckpointSeqTests(unittest.TestCase):
    """P1.1: checkpoint order by write sequence, not one
    at=now per tick — a crash on a tick where two sources changed restores both."""

    def test_crash_with_two_changed_sources_restores_both_cursors(self):
        with tempfile.TemporaryDirectory() as d:
            n = TwoSourceNative()
            m = Monitor(cfg(inbox_handles=['t1', 't2']), d, n)
            m.tick()  # baseline: both anchored, no events
            m.tick()  # steady: boxes seen, no events
            n.questions = {'t1': msg('q1', 1, 'Need approval t1', sender='t1', to='t1'),
                           't2': msg('q2', 1, 'Need approval t2', sender='t2', to='t2')}
            def boom():
                raise RuntimeError('crash_two_sources')
            m.state.save = boom
            with self.assertRaises(RuntimeError):  # both facts committed, checkpoint did not land
                m.tick()
            self.assertEqual(len(rows(Path(d) / 'facts.jsonl')), 2)
            m2 = Monitor(cfg(inbox_handles=['t1', 't2']), d, n)
            for h, inc in (('t1', 'i1'), ('t2', 'i2')):
                key = cursor_key('r', {'handle': h, 'incarnationId': inc})
                self.assertEqual(m2.state.data['sources'][key]['cursor'], '3', h)  # BOTH cursors restored
            self.assertEqual(len(m2.state.data['pending']), 2)
            r = m2.tick()
            self.assertEqual(r['events'], [])  # no duplicate facts after recovery


class TwoSourceNative:
    """Two stream terminals, each with its own terminal inbox; questions per handle."""

    def __init__(self):
        self.questions = {}; self.reads = []; self.cur = {'t1': 0, 't2': 0}

    def call(self, cmd, flags=(), timeout=8):
        if cmd == ('terminal', 'list'):
            return {'result': {'terminals': [{'handle': h, 'incarnationId': 'i' + h[1], 'connected': True,
                                              'tabId': h, 'leafId': h} for h in ('t1', 't2')],
                               'totalCount': 2, 'truncated': False,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}, 1
        if cmd == ('terminal', 'show'):
            h = flags[1]
            return {'result': {'terminal': {'handle': h, 'incarnationId': 'i' + h[1], 'connected': True}}}, 1
        if cmd == ('terminal', 'read'):
            h = flags[1]; self.reads.append(h)
            self.cur[h] += 1  # cursor advances every tick: a stale snapshot is detectable
            return {'result': {'terminal': {'tail': [], 'source': 'stream', 'nextCursor': str(self.cur[h]),
                                            'oldestCursor': '0', 'latestCursor': str(self.cur[h]), 'limited': False}}}, 1
        if cmd == ('orchestration', 'inbox'):
            h = flags[1]
            return {'result': {'messages': [self.questions[h]] if h in self.questions else []}}, 1
        if cmd == ('worktree', 'ps'):
            return {'result': {'worktrees': [], 'totalCount': 0, 'truncated': False,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}, 1
        raise ValueError(cmd)


class AllowlistBackoffTests(unittest.TestCase):
    """P1.4: the sender allowlist is built from policy only,
    independent of read errors/backoff — a backing-off sender's question in another
    inbox is delivered and its cursor does not skip the fact."""

    def test_backoff_sender_question_in_other_inbox_is_delivered(self):
        with tempfile.TemporaryDirectory() as d:
            n = BackoffPeerNative()
            m = Monitor(cfg(inbox_handles=['t1', 't2']), d, n)
            m.tick()  # t1 read fails -> backoff; t2 reads clean
            key1 = cursor_key('r', {'handle': 't1', 'incarnationId': 'i1'})
            self.assertGreater(m.state.data['sources'][key1]['backoff_until'], 0)
            n.inbox_t2 = [{'id': 'q-from-t1', 'sequence': 1, 'from_handle': 't1', 'to_handle': 't2',
                           'type': 'question', 'body': 'Need approval from t1',
                           'created_at': '2026-10-13T16:00:00Z'}]
            before = len(n.reads)
            r = m.tick()  # t1 still in backoff; its question sits in t2's inbox
            self.assertEqual([h for h in n.reads[before:] if h == 't1'], [])  # backoff respected: t1 not read
            s2 = session(r, 't2')
            self.assertEqual(s2['inbox_excluded_messages'], 0)  # NOT treated as unknown sender
            self.assertEqual(len(r['events']), 1)  # the question is delivered
            self.assertEqual(session(r, 't1')['content_coverage'], 'backoff')
            alerts = rows(Path(d) / 'attention.jsonl')
            self.assertEqual(len(alerts), 1)
            qid = list(m.state.data['pending'])[0]
            self.assertEqual(m.state.data['pending'][qid]['kind'], 'question')
            # the inbox checkpoint recorded the fact: the cursor did not skip past it
            seen = [v for v in m.state.data['inboxes'].values() if v.get('seen')]
            self.assertTrue(any('q-from-t1' in v['seen'] for v in seen))


class BackoffPeerNative:
    """t1: read errors (backoff). t2: clean stream whose terminal inbox can carry
    a message sent by t1."""

    def __init__(self):
        self.reads = []; self.inbox_t2 = []

    def call(self, cmd, flags=(), timeout=8):
        if cmd == ('terminal', 'list'):
            return {'result': {'terminals': [{'handle': h, 'incarnationId': 'i' + h[1], 'connected': True,
                                              'tabId': h, 'leafId': h} for h in ('t1', 't2')],
                               'totalCount': 2, 'truncated': False,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}, 1
        if cmd == ('terminal', 'show'):
            h = flags[1]
            return {'result': {'terminal': {'handle': h, 'incarnationId': 'i' + h[1], 'connected': True}}}, 1
        if cmd == ('terminal', 'read'):
            h = flags[1]; self.reads.append(h)
            if h == 't1':
                raise ValueError('t1_read_boom')
            return {'result': {'terminal': {'tail': [], 'source': 'stream', 'nextCursor': '1',
                                            'oldestCursor': '0', 'latestCursor': '1', 'limited': False}}}, 1
        if cmd == ('orchestration', 'inbox'):
            return {'result': {'messages': self.inbox_t2 if flags[1] == 't2' else []}}, 1
        if cmd == ('worktree', 'ps'):
            return {'result': {'worktrees': [], 'totalCount': 0, 'truncated': False,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}, 1
        raise ValueError(cmd)


class CliDeadlineTests(unittest.TestCase):
    """C1: absolute --deadline-utc lifts the 3h cap; no flag keeps old behavior."""
    def test_deadline_flag_lifts_duration_cap(self):
        end = resolve_deadline('2099-01-01T00:00:00Z', 999_999, 100.0, now_epoch=1_000_000.0)
        self.assertGreater(end, 100.0 + 3600)  # far beyond the old 3h cap, bounded by the moment

    def test_past_deadline_and_bad_format_refused_at_start(self):
        with self.assertRaises(SystemExit):
            resolve_deadline('2020-01-01T00:00:00Z', 3600, 0.0, now_epoch=time.time())
        with self.assertRaises(SystemExit):
            resolve_deadline('not-a-date', 3600, 0.0, now_epoch=time.time())

    def test_no_flag_keeps_old_cap(self):
        with self.assertRaises(SystemExit):
            resolve_deadline(None, 20000, 0.0, now_epoch=0.0)
        self.assertEqual(resolve_deadline(None, 10800, 5.0, now_epoch=0.0), 10805.0)


class StdoutPendingTests(unittest.TestCase):
    """C2: one flushed JSON line per NEW pending; no raw terminal, text <=200."""
    def test_new_pending_prints_one_line_with_truncated_text(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            seen = []; m.on_pending = seen.append
            n.terminal_messages = [{**msg('q', 1, 'Need approval for X' * 30), 'to_handle': 't'}]
            m.tick()
            self.assertEqual(len(seen), 1)
            row = seen[0]
            for field in ('event_id', 'effect_id', 'category', 'source', 'detected_at', 'text'):
                self.assertIn(field, row)
            self.assertLessEqual(len(row['text']), 200)
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)  # line only after the durable commit

    def test_same_effect_no_repeat_new_effect_prints_again(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            seen = []; m.on_pending = seen.append
            n.terminal_messages = [{**msg('q', 1, 'Need approval'), 'to_handle': 't'}]
            m.tick()
            m.tick()  # repeated tick of the same effect: no second line
            self.assertEqual(len(seen), 1)
            n.terminal_messages = [{**msg('q', 1, 'Need approval for Y'), 'to_handle': 't'}]
            m.tick()  # new substantive fact: new effect, exactly one more line
            self.assertEqual(len(seen), 2)
            self.assertNotEqual(seen[0]['effect_id'], seen[1]['effect_id'])


    def test_same_effect_changed_text_no_repeat(self):
        # P1.2 corrected contract: for SOFT facts the terminal text is the
        # substantive fact — identical text (repaint) keeps the same effect and
        # never reprints; a changed text is a NEW effect and prints once.
        with tempfile.TemporaryDirectory() as d:
            n = TailNative(); m = Monitor(cfg(), d, n); m.tick()  # anchor read
            seen = []; m.on_pending = seen.append
            n.tail = ['waiting for your approval']
            m.tick()
            self.assertEqual(len(seen), 1)
            n.tail = ['waiting for your approval']
            m.tick()
            self.assertEqual(len(seen), 1)  # repaint: same effect, no reprint
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)
            n.tail = ['permission denied while applying patch']
            m.tick()
            self.assertEqual(len(seen), 2)  # changed soft text: new effect, one more line
            self.assertNotEqual(seen[0]['effect_id'], seen[1]['effect_id'])


class SyntheticInjectTests(unittest.TestCase):
    """C3: exactly one synthetic pending, prefixed ids, no inbox reads, no sends."""
    def test_inject_synthetic_once_prefixes_and_persists(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n)
            seen = []; m.on_pending = seen.append
            fx = inject_synthetic(m, 'E2E route check')
            self.assertIsNotNone(fx)
            self.assertTrue(fx.startswith('synthetic-'))
            self.assertEqual(len(seen), 1)
            row = seen[0]
            self.assertEqual(row['source'], 'synthetic')
            self.assertTrue(row['event_id'].startswith('synthetic-'))
            self.assertEqual(row['effect_id'], fx)
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)
            self.assertEqual(len(rows(Path(d) / 'facts.jsonl')), 1)

    def test_inject_synthetic_repeat_no_second_output(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n)
            seen = []; m.on_pending = seen.append
            self.assertIsNotNone(inject_synthetic(m, 'E2E route check'))
            self.assertIsNone(inject_synthetic(m, 'E2E route check'))  # repeat is a no-op
            self.assertEqual(len(seen), 1)
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)
            self.assertEqual(len(rows(Path(d) / 'facts.jsonl')), 1)


class TailNative:
    """Stream source with controllable tail text (no run inbox messages)."""
    def __init__(self):
        self.tail = []; self.cursor = 0

    def call(self, cmd, flags=(), timeout=8):
        if cmd == ('terminal', 'list'):
            return {'result': {'terminals': [{'handle': 't', 'incarnationId': 'i', 'connected': True,
                                              'tabId': 'a', 'leafId': 'b'}], 'totalCount': 1, 'truncated': False,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}, 1
        if cmd == ('terminal', 'show'):
            return {'result': {'terminal': {'handle': 't', 'incarnationId': 'i', 'connected': True}}}, 1
        if cmd == ('terminal', 'read'):
            self.cursor += 1
            return {'result': {'terminal': {'tail': self.tail, 'source': 'stream',
                                            'nextCursor': str(self.cursor), 'oldestCursor': '0',
                                            'latestCursor': str(self.cursor), 'limited': False}}}, 1
        if cmd == ('worktree', 'ps'):
            return {'result': {'worktrees': [], 'totalCount': 0, 'truncated': False,
                               'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}, 1
        raise ValueError(cmd)


class RecoveryEffectsTests(unittest.TestCase):
    """P1.1: replay of older attention rows never downgrades a newer saved state."""
    def test_two_effects_resolved_stays_resolved_after_restart(self):
        # E1 -> E2 (new fact) -> enqueue -> resolved receipt for E2 -> restart:
        # the older E1 row must not drag the newer E2 back to detected
        # (reviewer repro recovery).
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval for X'), 'to_handle': 't'}]
            m.tick()
            qid = next(iter(m.state.data['pending']))
            n.terminal_messages = [{**msg('q', 1, 'Need approval for Y'), 'to_handle': 't'}]
            m.tick()
            m.enqueue(qid, 'w', 1)
            fx = m.state.data['pending'][qid]['effect_id']
            self.assertTrue(m.record_receipt({'effect_id': fx, 'owner': 'w', 'generation': 1,
                                              'attempt': 1, 'stage': 'resolved', 'observed_at': 't2'})['accepted'])
            m2 = Monitor(cfg(), d, n)  # restart
            self.assertEqual(m2.state.data['pending'][qid]['stage'], 'resolved')
            self.assertEqual(m2.state.data['pending'][qid]['effect_id'], fx)

    def test_two_effects_enqueued_keeps_owner_and_attempts_after_restart(self):
        # P1 recovery (codex): E1 row sits before the current E2 row in the attention
        # log; an enqueued E2 must restart with its owner and attempt, not as unowned.
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval for X'), 'to_handle': 't'}]
            m.tick()
            qid = next(iter(m.state.data['pending']))
            n.terminal_messages = [{**msg('q', 1, 'Need approval for Y'), 'to_handle': 't'}]
            m.tick()
            m.enqueue(qid, 'w', 1)
            fx = m.state.data['pending'][qid]['effect_id']
            m2 = Monitor(cfg(), d, n)  # restart
            entry = m2.state.data['pending'][qid]
            self.assertEqual(entry['effect_id'], fx)
            self.assertEqual(entry['stage'], 'enqueued')
            self.assertEqual(entry['owner'], 'w')
            self.assertEqual(entry['attempts'], m.state.data['pending'][qid]['attempts'])

    def test_row_newer_than_saved_state_wins(self):
        # crash between the attention append and state.save: the appended row for
        # a NEW effect is newer than the saved previous effect and wins.
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval for X'), 'to_handle': 't'}]
            m.tick()
            qid = next(iter(m.state.data['pending']))
            saved = dict(m.state.data['pending'][qid])
            n.terminal_messages = [{**msg('q', 1, 'Need approval for Y'), 'to_handle': 't'}]
            m.tick()
            fx2 = m.state.data['pending'][qid]['effect_id']
            m.state.data['pending'][qid] = saved  # pretend the older state was on disk
            m.state.save()
            m2 = Monitor(cfg(), d, n)
            self.assertEqual(m2.state.data['pending'][qid]['effect_id'], fx2)
            self.assertEqual(m2.state.data['pending'][qid]['stage'], 'detected')


class SoftStreamNative(DualNative):
    """Stream source with a soft (no wait, no inbox message) terminal text."""
    text = 'working'; cursor = 1
    def call(self, cmd, flags=()):
        if cmd == ('terminal', 'read'):
            return {'result': {'terminal': {'tail': [self.text], 'source': 'stream',
                                            'nextCursor': str(self.cursor), 'latestCursor': str(self.cursor),
                                            'oldestCursor': '0', 'limited': False}}}, 1
        return super().call(cmd, flags)


class SoftFactTests(unittest.TestCase):
    """P1.2: soft terminal facts are substantiated by the text:
    A->B is a new effect, A->A (repaint) is not (reviewer repro soft)."""
    def test_soft_text_change_is_new_effect_same_text_is_not(self):
        with tempfile.TemporaryDirectory() as d:
            n = SoftStreamNative(); m = Monitor(cfg(), d, n); m.tick()
            n.text = 'Tests FAILED A'; n.cursor = 2; m.tick()
            n.text = 'Tests FAILED B'; n.cursor = 3; m.tick()
            alerts = rows(Path(d) / 'attention.jsonl')
            self.assertEqual(len(alerts), 2)  # A->B: new effect on the same question
            self.assertEqual(alerts[1]['question_id'], alerts[0]['question_id'])
            n.text = 'Tests FAILED B'; n.cursor = 4; m.tick()
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 2)  # A->A repaint: no new effect


class GapInboxIndependenceTests(unittest.TestCase):
    """P1.3: a retention gap never discards an independently read inbox question
    (reviewer repro gap); the lost terminal window stays explicit unknown."""
    def test_gap_plus_inbox_question_raises_pending(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            collect = m.collect
            def with_gap(meta, deadline=None):
                result = collect(meta, deadline=deadline); result['gaps'].append('retention_gap'); return result
            m.collect = with_gap
            n.terminal_messages = [{**msg('q', 1, 'Need approval'), 'to_handle': 't'}]
            r = m.tick()
            self.assertEqual(len(m.state.data['pending']), 1)  # the question survived the gap
            s = session(r)
            self.assertEqual(s['retention_window'], 'unknown')  # the lost window is still unknown
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)


class BackoffInboxIndependenceTests(unittest.TestCase):
    """P1.4: a source in terminal backoff still has its own terminal/Run inbox
    polled — a stream failure must not silence an independent message channel."""
    def test_backoff_source_own_inbox_still_polled(self):
        with tempfile.TemporaryDirectory() as d:
            class PeerInbox(BackoffPeerNative):
                def __init__(self):
                    super().__init__(); self.inbox_t1 = []
                def call(self, cmd, flags=(), timeout=8):
                    if cmd == ('orchestration', 'inbox') and flags[1] == 't1':
                        return {'result': {'messages': self.inbox_t1}}, 1
                    return super().call(cmd, flags, timeout)
            n = PeerInbox()
            m = Monitor(cfg(inbox_handles=['t1', 't2']), d, n)
            m.tick()  # t1 read fails -> backoff
            n.inbox_t1 = [{'id': 'q1', 'sequence': 1, 'from_handle': 't2', 'to_handle': 't1',
                           'type': 'question', 'body': 'Need approval',
                           'created_at': '2026-10-13T16:00:00Z'}]
            r = m.tick()  # t1 terminal read skipped, its own inbox still polled
            self.assertEqual(len(r['events']), 1)  # the question is not lost
            s1 = session(r, 't1')
            self.assertEqual(s1['content_coverage'], 'backoff')  # terminal stays explicit unknown
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)


class StreamErrorInboxTests(unittest.TestCase):
    """B1: the FIRST stream error must not consume an independently read inbox
    question; the next backoff tick stays honest without a duplicate."""
    def test_first_read_error_inbox_question_survives(self):
        with tempfile.TemporaryDirectory() as d:
            class FailsRead(DualNative):
                fail = False
                def call(self, cmd, flags=()):
                    if self.fail and cmd == ('terminal', 'read'):
                        raise ValueError('offline_read_failure')
                    return super().call(cmd, flags)
            n = FailsRead(); m = Monitor(cfg(), d, n); m.tick()
            n.fail = True
            n.terminal_messages = [{**msg('q', 1, 'Need approval'), 'to_handle': 't'}]
            r1 = m.tick()
            self.assertEqual(len(m.state.data['pending']), 1)  # the question is not lost
            s1 = session(r1)
            self.assertEqual(s1['content_coverage'], 'unknown')  # stream stays explicit unknown
            r2 = m.tick()  # backoff tick: the fact was checkpointed, no duplicate effect
            self.assertEqual(len(rows(Path(d) / 'attention.jsonl')), 1)
            self.assertEqual(r2['events'], [])


class RetryBudgetResetTests(unittest.TestCase):
    """B2: a new effect starts with a fresh transport retry budget; E1 retries=5
    must not cap E2, and the reset survives a restart."""
    def test_new_effect_retry_budget_reset(self):
        with tempfile.TemporaryDirectory() as d:
            m = Monitor(cfg(), d, DualNative())
            e = new_entry('Q', 'E1', 'question', 't', 't0')
            for _ in range(5):
                e = redeliver(e)
            m.state.data['pending']['Q'] = update_effect(e, 'E2', 't1')
            m.enqueue('Q', 'w', 1)
            result = m.redeliver('Q')
            self.assertEqual(result['transport_retries'], 1)  # fresh budget, not 6
            self.assertNotEqual(result['delivery'], 'backoff_capped')
            m2 = Monitor(cfg(), d, DualNative())  # restart
            self.assertEqual(m2.state.data['pending']['Q']['transport_retries'], 1)


class HistoryDurabilityTests(unittest.TestCase):
    """B3: the new effect's history is durable — it survives a crash before
    state.save because the attention projection inside FactStore carries it."""
    def test_history_survives_crash_before_state_save(self):
        with tempfile.TemporaryDirectory() as d:
            n = DualNative(); m = Monitor(cfg(), d, n); m.tick()
            n.terminal_messages = [{**msg('q', 1, 'Need approval for X'), 'to_handle': 't'}]
            m.tick()
            q = next(iter(m.state.data['pending']))
            effect1 = m.state.data['pending'][q]['effect_id']
            def crash():
                raise RuntimeError('offline_crash_before_state_save')
            m.state.save = crash
            n.terminal_messages = [{**msg('q', 1, 'Need approval for Y'), 'to_handle': 't'}]
            with self.assertRaises(RuntimeError):
                m.tick()
            recovered = Monitor(cfg(), d, n).state.data['pending'][q]
            self.assertNotEqual(recovered['effect_id'], effect1)  # E2 committed
            self.assertEqual(len(recovered['history']), 1)  # E1 in durable history
            self.assertEqual(recovered['history'][0]['effect_id'], effect1)
            self.assertIn('detected_at', recovered['history'][0]['timestamps'])


class SingleFlightTests(unittest.TestCase):
    """C4: flock on state-dir/lock already exists; a second process must refuse."""
    def test_second_process_refuses_locked_state_dir(self):
        here = Path(__file__).parent
        with tempfile.TemporaryDirectory() as d:
            fh = open(Path(d) / 'lock', 'w')
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                # nonexistent config: the refusal happens before any config read,
                # so a broken lock (mutation) can never reach a real orca call.
                p = subprocess.run([sys.executable, 'scanner_v31.py', '--config', str(Path(d) / 'absent.json'),
                                    '--state-dir', d, '--once'], capture_output=True, text=True,
                                   cwd=here, timeout=30)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn('another monitor owns', p.stderr)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN); fh.close()


if __name__ == '__main__':
    unittest.main()
