import json
import tempfile
import unittest
from pathlib import Path
from scanner_v31 import classify, cursor_key, inventory, allowed, inbox_delta, terminal_delta, State


class ScannerContractTests(unittest.TestCase):
    def test_quiet_is_not_stalled(self):
        self.assertEqual(classify('', {'connected': True}, [])['state'], 'quiet')
        self.assertEqual(classify('', {'connected': False}, [])['state'], 'unknown')

    def test_explicit_question_prioritized_without_jev(self):
        r = classify('Need approval to continue', {}, [{'id':'m1','type':'question','read':False}])
        self.assertEqual(r['attention'], 'question')
        self.assertTrue(r['hard_attention'])
        self.assertFalse(r['ambiguous'])

    def test_worker_done_is_result_not_accepted(self):
        r = classify('', {}, [{'id':'m2','type':'worker_done'}])
        self.assertEqual(r['attention'], 'result')
        self.assertNotEqual(r['state'], 'accepted')

    def test_meta_unknown_not_success(self):
        with self.assertRaises(ValueError):
            inventory({'result': {'somethingElse': []}})

    def test_preview_dropped(self):
        rows, cov = inventory({'result':{'terminals':[{'handle':'t','incarnationId':'i','preview':'private text','connected':True}], 'totalCount':1, 'truncated':False,'hostScope':{'hostIds':['local'],'omittedHostIds':[]}}})
        self.assertNotIn('preview', rows[0])
        self.assertEqual(cov['listed'],1)

    def test_incarnation_fences_cursor(self):
        self.assertNotEqual(cursor_key('r', {'handle':'t','incarnationId':'i'}), cursor_key('r', {'handle':'t','incarnationId':'j'}))

    def test_excluded_worktree_blocks_content(self):
        self.assertFalse(allowed({'handle':'ok','worktreePath':'/x/excluded-demo-worktree'}, {'exclude_path_fragments':['excluded-demo-worktree']})[0])

    def test_inbox_overlap_and_edited_messages(self):
        old={'sequence':10,'seen':{'m1':'old'}}
        rows=[{'id':'m2','sequence':11,'type':'question'},{'id':'m1','sequence':10,'type':'status','body':'edited'}]
        new, state, gap=inbox_delta(rows,old,2)
        self.assertEqual(len(new),2)
        self.assertFalse(gap)
        self.assertEqual(state['sequence'],11)

    def test_inbox_missing_anchor_marks_gap(self):
        _, _, gap=inbox_delta([{'id':'m3','sequence':13}],{'sequence':10,'seen':{'m1':'x'}},1)
        self.assertTrue(gap)

    def test_cursor_truncation_detected(self):
        text, nxt, gaps=terminal_delta({'result':{'terminal':{'tail':['new'],'oldestCursor':'10','nextCursor':'15','latestCursor':'15','limited':False,'source':'stream'}}},'5')
        self.assertEqual(nxt,'15')
        self.assertIn('retention_gap',gaps)

    def test_cursor_does_not_accept_screen(self):
        with self.assertRaises(ValueError):
            terminal_delta({'result':{'terminal':{'tail':['screen'],'source':'screen','nextCursor':None}}},'0')

    def test_state_persisted_atomically(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json'; s=State(p); s.data['tick']=7; s.save()
            self.assertEqual(State(p).data['tick'],7)

    def test_approval_is_waiting_human(self):
        r=classify('', {'agentWait':{'source':'prompt-text','reason':'agent-approval-prompt','since':1000}}, [])
        self.assertEqual(r['state'],'waiting_interactive')
        self.assertTrue(r['hard_attention'])

    def test_ambiguous_only_changed_text(self):
        self.assertFalse(classify('', {'connected':True}, [])['ambiguous'])
        self.assertTrue(classify('I need to think about the next step', {'connected':True}, [])['ambiguous'])

    def test_known_progress_not_sure_running(self):
        r=classify('Building assets 10/30', {'connected':True}, [])
        self.assertEqual(r['state'],'activity_observed')
        self.assertFalse(r['ambiguous'])

if __name__ == '__main__':
    unittest.main()

class ReviewRegressionTests(unittest.TestCase):
    def test_unknown_scope_not_complete(self):
        _,cov=inventory({'result':{'terminals':[],'totalCount':0,'truncated':False}})
        self.assertFalse(cov['complete'])

    def test_count_mismatch_not_complete(self):
        _,cov=inventory({'result':{'terminals':[],'totalCount':1,'truncated':False,'hostScope':{'hostIds':['local'],'omittedHostIds':[]}}})
        self.assertFalse(cov['complete'])

    def test_question_at_start_long_delta_not_lost(self):
        from scanner_v31 import safe_text, MAX_OUTPUT
        text='Need approval to continue\n' + 'build log\n'*2000
        r=classify(safe_text(text,limit=MAX_OUTPUT),{'connected':True},[])
        self.assertEqual(r['attention'],'question')

    def test_events_dedup_after_restart(self):
        from scanner_v31 import EventLog
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'events.jsonl'
            self.assertTrue(EventLog(path,'id').emit({'id':'one'}))
            self.assertFalse(EventLog(path,'id').emit({'id':'one'}))
            self.assertEqual(len(path.read_text().splitlines()),1)

    def test_existing_question_classified(self):
        r=classify('Need approval to continue',{'connected':True},[])
        self.assertEqual(r['attention'],'question')

class PersistenceAndSourceTests(unittest.TestCase):
    def test_partial_line_does_not_corrupt_next_event(self):
        from scanner_v31 import EventLog
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'events.jsonl'; path.write_text('{"incomplete":')
            self.assertTrue(EventLog(path,'id').emit({'id':'intact'}))
            self.assertFalse(EventLog(path,'id').emit({'id':'intact'}))
            self.assertEqual(json.loads(path.read_text().splitlines()[-1]), {'id':'intact'})

    def test_source_transition_rebaselines_and_fences_identity(self):
        from scanner_v31 import Monitor
        class FakeNative:
            def __init__(self): self.read_flags=[]
            def call(self,cmd,flags=(),timeout=8):
                if cmd==('terminal','show'):
                    return {'result':{'terminal':{'handle':'t','incarnationId':'i'}}},0
                self.read_flags.append(flags)
                return {'result':{'terminal':{'tail':['new source'],'source':'stream','nextCursor':'4','oldestCursor':'0','latestCursor':'4'}}},0
        with tempfile.TemporaryDirectory() as d:
            fake=FakeNative(); mon=Monitor({'runtime_id':'r'},d,fake)
            key=cursor_key('r',{'handle':'t','incarnationId':'i'})
            mon.state.data['sources'][key]={'source':'screen','snapshot_hash':'old'}
            r=mon.collect({'handle':'t','incarnationId':'i'})
            self.assertTrue(r['baseline']); self.assertIn('source_changed',r['gaps'])
            self.assertNotIn('--cursor',fake.read_flags[0])
