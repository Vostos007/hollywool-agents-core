"""Inbox-only deployments never read terminal content or previews."""
import tempfile
import unittest
from scanner_v31 import Monitor
from test_scanner_v31 import RunNative

class InboxOnlyNative(RunNative):
    def __init__(self):
        super().__init__()
        self.calls=[]
    def call(self, command, flags=(), **kwargs):
        self.calls.append((command, list(flags)))
        if command in (('terminal','read'),('terminal','show')):
            raise AssertionError('terminal content must never be requested')
        return super().call(command,flags)

class InboxOnlyTests(unittest.TestCase):
    def config(self):
        return {'inbox_only':True,'content_handles':['t'],'inbox_handles':['t'],
                'run_bindings':{'t':{'run_id':'run_test','generation':1}},'own_sender':'dot','expected_incarnations':{'t':'i'}}
    def test_question_is_detected_without_terminal_reads_or_previews(self):
        with tempfile.TemporaryDirectory() as directory:
            native=InboxOnlyNative(); monitor=Monitor(self.config(),directory,native)
            monitor.tick()
            native.messages=[{'id':'q','sequence':1,'from_handle':'t','to_handle':'run:run_test','type':'question','body':'Question','created_at':'2026-10-15T12:00:00Z'}]
            result=monitor.tick()
            self.assertEqual(len(result['events']),1)
            self.assertTrue(monitor.state.data['pending'])
            self.assertEqual(result['sessions'][0]['content_coverage'],'inbox_only')
            self.assertNotIn('read_error_backoff',result['sessions'][0]['gaps'])
            self.assertFalse(any(command in (('terminal','read'),('terminal','show')) for command,_ in native.calls))
            self.assertEqual(monitor.tick()['events'],[])
    def test_positive_allowlist_required_before_any_call(self):
        for changes in ({'content_handles':None},{'content_handles':[]},{'content_handles':'t'},
                        {'inbox_handles':[]},{'inbox_handles':['foreign']},{'inbox_only':'true'},
                        {'expected_incarnations':None},{'expected_incarnations':{}},{'expected_incarnations':{'t':''}}):
            with self.subTest(changes=changes),tempfile.TemporaryDirectory() as directory:
                native=InboxOnlyNative()
                with self.assertRaises(ValueError): Monitor({**self.config(),**changes},directory,native)
                self.assertEqual(native.calls,[])
    def test_content_calls_are_fenced_even_if_called_directly(self):
        with tempfile.TemporaryDirectory() as directory:
            native=InboxOnlyNative(); monitor=Monitor(self.config(),directory,native)
            for command in (('terminal','read'),('terminal','show')):
                with self.assertRaisesRegex(ValueError,'terminal_content_disabled'):
                    monitor._native_call(command,[])
            self.assertEqual(native.calls,[])
    def test_rebound_run_is_not_read(self):
        with tempfile.TemporaryDirectory() as directory:
            native=InboxOnlyNative(); native.generation=2
            result=Monitor(self.config(),directory,native).tick()
            self.assertEqual(native.read_recipients,['t'])
            self.assertIn('inbox_run_owner_or_generation_changed',result['sessions'][0]['gaps'])

    def test_non_allowlisted_terminal_and_sender_only_are_never_polled(self):
        class InventoryNative(InboxOnlyNative):
            def call(self, command, flags=(), **kwargs):
                result, timing=super().call(command,flags,**kwargs)
                if command==('terminal','list'):
                    rows=result['result']['terminals']
                    rows.extend([dict(rows[0],handle='foreign'),dict(rows[0],handle='sender')])
                    result['result']['totalCount']=len(rows)
                return result,timing
        with tempfile.TemporaryDirectory() as directory:
            config=self.config(); config['content_handles'].append('sender'); config['expected_incarnations']['sender']='i'
            native=InventoryNative(); result=Monitor(config,directory,native).tick()
            self.assertEqual(native.read_recipients,['t','run:run_test'])
            self.assertEqual({row['handle']:row['content_coverage'] for row in result['sessions']}['foreign'],'content_not_verified')
            self.assertEqual({row['handle']:row['content_coverage'] for row in result['sessions']}['sender'],'sender_metadata_only')

    def test_rebound_terminal_is_rejected_before_inbox_read(self):
        class ReboundNative(InboxOnlyNative):
            incarnation='i'
            def call(self, command, flags=(), **kwargs):
                result,timing=super().call(command,flags,**kwargs)
                if command==('terminal','list'):
                    result['result']['terminals'][0]['incarnationId']=self.incarnation
                return result,timing
        with tempfile.TemporaryDirectory() as directory:
            native=ReboundNative(); monitor=Monitor(self.config(),directory,native)
            monitor.tick(); native.read_recipients.clear(); native.incarnation='new'
            result=monitor.tick()
            self.assertEqual(native.read_recipients,[])
            self.assertEqual(result['sessions'][0]['content_coverage'],'incarnation_not_verified')
            with self.assertRaisesRegex(ValueError,'inbox_recipient_not_current'):
                monitor.collect({'handle':'t','incarnationId':'new'})

if __name__=='__main__': unittest.main()
