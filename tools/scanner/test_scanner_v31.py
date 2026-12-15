import tempfile,unittest,json
from pathlib import Path
from scanner_v31 import Monitor,inbox_delta,MAX_OUTPUT
from test_scanner_v31_frames import Native
class RunNative(Native):
 def __init__(self):
  super().__init__();self.messages=[];self.read_recipients=[];self.generation=1;self.change_during=False;self.run_reads=0
 def call(self,cmd,flags=()):
  if cmd==('orchestration','run-show'):
   self.run_reads+=1
   return {'result':{'run':{'id':'run_test','coordinator_handle':'t','consumer_generation':2 if self.change_during and self.run_reads%2==0 else self.generation}}},1
  if cmd==('orchestration','inbox'):
   self.read_recipients.append(flags[1]);return {'result':{'messages':self.messages if flags[1].startswith('run:') else []}},1
  return super().call(cmd,flags)
class RunInboxTests(unittest.TestCase):
 def config(self):return {'inbox_handles':['t'],'run_bindings':{'t':{'run_id':'run_test','generation':1}},'own_sender':'dot'}
 def message(self,id,sequence,body='',sender='t',type='question'):
  return {'id':id,'sequence':sequence,'from_handle':sender,'to_handle':'run:run_test','type':type,'body':body,'created_at':'2026-10-13T16:00:00Z'}
 def test_run_addressed_question_after_baseline_detected(self):
  with tempfile.TemporaryDirectory() as d:
   n=RunNative();m=Monitor(self.config(),d,n);m.tick();n.messages=[self.message('q',1,'Need approval')]
   r=m.tick();self.assertEqual(n.read_recipients,['t','run:run_test']*2);self.assertEqual(len(r['events']),1)
   e=json.loads((Path(d)/'events.jsonl').read_text());self.assertEqual(e['inbox_recipient'],['t','run:run_test']);self.assertTrue(e['baseline_label']['hard_attention'])
   self.assertEqual(m.tick()['events'],[])
 def test_self_sent_commands_not_alerted(self):
  with tempfile.TemporaryDirectory() as d:
   n=RunNative();m=Monitor(self.config(),d,n);m.tick();n.messages=[self.message('q',1,'Please do task',sender='dot')]
   r=m.tick();self.assertEqual(r['events'],[]);self.assertEqual(r['sessions'][0]['inbox_excluded_messages'],1)
 def test_unknown_sender_body_not_classified(self):
  with tempfile.TemporaryDirectory() as d:
   n=RunNative();m=Monitor(self.config(),d,n);m.tick();n.messages=[self.message('q',1,'FATAL secret',sender='excluded')]
   r=m.tick();self.assertEqual(r['events'],[]);self.assertFalse((Path(d)/'events.jsonl').exists())
 def test_run_rebinding_fails_closed(self):
  with tempfile.TemporaryDirectory() as d:
   n=RunNative();n.generation=2;m=Monitor(self.config(),d,n);r=m.tick()
   self.assertEqual(n.read_recipients,['t']);self.assertIn('inbox_run_owner_or_generation_changed',r['sessions'][0]['gaps']);self.assertEqual(len(m.state.data['inboxes']),1)
 def test_run_changes_during_read_no_checkpoint(self):
  with tempfile.TemporaryDirectory() as d:
   n=RunNative();n.change_during=True;n.messages=[self.message('q',1)]
   m=Monitor(self.config(),d,n);r=m.tick();self.assertEqual(len(m.state.data['inboxes']),1);self.assertIn('inbox_run_owner_changed_during_inbox',r['sessions'][0]['gaps'])
 def test_long_message_beginning_is_classified(self):
  with tempfile.TemporaryDirectory() as d:
   n=RunNative();m=Monitor(self.config(),d,n);m.tick();n.messages=[self.message('s',1,'Need approval to continue\n'+'log\n'*2000,type='status')]
   r=m.tick();self.assertEqual(r['sessions'][0]['attention'],'question')
 def test_scope_domains_explicit(self):
  with tempfile.TemporaryDirectory() as d:
   n=RunNative();m=Monitor(self.config(),d,n);r=m.tick();c=r['coverage']['message_sources']
   self.assertEqual(c['run_inbox_read'],1);self.assertEqual(c['terminal_inbox_read'],1);self.assertFalse(c['all_messages_complete'])
 def test_full_window_no_sequence_and_missing_id_overlap_marks_gap(self):
  first=[{'id':'old','type':'status'}]
  _,state,_=inbox_delta(first,{},1)
  _,_,gap=inbox_delta([{'id':'new','type':'question'}],state,1)
  self.assertTrue(gap)
 def test_read_and_delivery_transport_only_are_not_new_content(self):
  row=self.message('q',1,'Question');_,state,_=inbox_delta([row],{},100)
  changed={**row,'read':1,'delivery_contract':'new-transport-marker'}
  new,_,_=inbox_delta([changed],state,100);self.assertEqual(new,[])
 def test_superseded_body_cannot_realert(self):
  with tempfile.TemporaryDirectory() as d:
   n=RunNative();m=Monitor(self.config(),d,n);m.tick()
   n.messages=[{**self.message('q',1,'Need approval to continue FATAL'),'delivery_contract':'superseded'}]
   r=m.tick();self.assertEqual(r['events'],[]);self.assertIsNone(r['sessions'][0]['attention'])
 def test_oversized_message_marks_explicit_gap(self):
  with tempfile.TemporaryDirectory() as d:
   n=RunNative();m=Monitor(self.config(),d,n);m.tick()
   n.messages=[self.message('q',1,'Important first bytes'+('x'*MAX_OUTPUT),type='status')]
   r=m.tick();self.assertIn('inbox_message_content_truncated',r['sessions'][0]['gaps'])
   event=json.loads((Path(d)/'events.jsonl').read_text());self.assertTrue(event['messages'][0]['body_truncated'])
if __name__=='__main__':unittest.main()

class DualNative(RunNative):
 def __init__(self):
  super().__init__();self.terminal_messages=[];self.terminal_failure=False
 def call(self,cmd,flags=()):
  if cmd==('orchestration','inbox') and flags[1]=='t':
   self.read_recipients.append('t')
   if self.terminal_failure:raise ValueError('terminal_mailbox_unavailable')
   return {'result':{'messages':self.terminal_messages}},1
  return super().call(cmd,flags)

class DualInboxTests(unittest.TestCase):
 config=RunInboxTests.config
 message=RunInboxTests.message
 def test_terminal_question_not_lost_when_run_is_empty(self):
  with tempfile.TemporaryDirectory() as d:
   n=DualNative();m=Monitor(self.config(),d,n);m.tick()
   n.terminal_messages=[{**self.message('tq',2,'Need answer'),'to_handle':'t'}]
   r=m.tick();self.assertEqual(r['sessions'][0]['attention'],'question')
   e=json.loads((Path(d)/'events.jsonl').read_text());self.assertEqual(e['messages'][0]['inbox_kind'],'terminal');self.assertFalse(e['existing_observation'])
   self.assertEqual(m.tick()['events'],[])
 def test_each_mailbox_checkpoint_is_independent(self):
  with tempfile.TemporaryDirectory() as d:
   n=DualNative();m=Monitor(self.config(),d,n);m.tick();self.assertEqual(len(m.state.data['inboxes']),2)
   n.terminal_failure=True;n.messages=[self.message('rq',1,'Need answer')]
   r=m.tick();self.assertEqual(r['sessions'][0]['attention'],'question')
   self.assertEqual(r['coverage']['message_sources']['terminal_inbox_read'],0);self.assertEqual(r['coverage']['message_sources']['run_inbox_read'],1)
 def test_terminal_baseline_does_not_hide_new_run_question(self):
  with tempfile.TemporaryDirectory() as d:
   n=DualNative();m=Monitor(self.config(),d,n);m.tick()
   from scanner_v31 import cursor_key
   terminal_key=next(k for k in m.state.data['inboxes'] if k in m.state.data['sources'])
   del m.state.data['inboxes'][terminal_key]
   n.terminal_messages=[{**self.message('old',1,'Old existing question'),'to_handle':'t'}]
   n.messages=[self.message('new',2,'Fresh question')]
   r=m.tick();e=json.loads((Path(d)/'events.jsonl').read_text());self.assertFalse(e['existing_observation']);self.assertTrue(e['baseline_label']['hard_attention'])
   self.assertEqual({x['id']:x['existing_observation'] for x in e['messages']},{'old':True,'new':False})
 def test_full_terminal_window_gap_does_not_hide_run(self):
  with tempfile.TemporaryDirectory() as d:
   n=DualNative();c=self.config();c['inbox_limit']=1;m=Monitor(c,d,n)
   n.terminal_messages=[{**self.message('old',None,type='status'),'to_handle':'t'}];m.tick()
   n.terminal_messages=[{**self.message('new',None,type='status'),'to_handle':'t'}]
   n.messages=[];r=m.tick()
   boxes=r['sessions'][0]['inboxes'];self.assertIn('inbox_window_gap',boxes[0]['gaps']);self.assertEqual(boxes[1]['gaps'],[])

class SourceAdditionTests(unittest.TestCase):
 def test_old_question_in_new_run_source_remains_existing(self):
  with tempfile.TemporaryDirectory() as d:
   n=DualNative();config={'inbox_handles':['t']};m=Monitor(config,d,n);m.tick()
   config['run_bindings']={'t':{'run_id':'run_test','generation':1}}
   n.messages=[RunInboxTests.message(self,'old',1,'Old question')]
   r=m.tick();event=json.loads((Path(d)/'events.jsonl').read_text())
   self.assertTrue(event['existing_observation']);self.assertFalse(event['baseline_label']['hard_attention'])
