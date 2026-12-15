import json,tempfile,unittest
from pathlib import Path
from scanner_v31 import snapshot_delta,classify,Monitor,interactive_wait
class FrameDiffTests(unittest.TestCase):
 def test_repaint_does_not_repeat_old_error(self):
  text='Earlier tests FAILED\nNow building\nstatus 1'
  _,hashes,baseline=snapshot_delta(text,{})
  delta,_,baseline=snapshot_delta('Earlier tests FAILED\nNow building\nstatus 2',{'line_hashes':hashes})
  self.assertEqual(delta,'status 2');self.assertFalse(baseline);self.assertIsNone(classify(delta,{},[])['attention'])
 def test_real_new_failure_preserved(self):
  _,hashes,_=snapshot_delta('Building\nstatus 1',{})
  delta,_,_=snapshot_delta('Building\nTests FAILED\nstatus 2',{'line_hashes':hashes})
  r=classify(delta,{},[]);self.assertEqual(r['attention'],'blocker');self.assertFalse(r['hard_attention']);self.assertTrue(r['ambiguous'])
 def test_only_deletion_no_new_event(self):
  _,hashes,_=snapshot_delta('Old error FAILED\nBuilding',{})
  self.assertEqual(snapshot_delta('Building',{'line_hashes':hashes})[0],'')
 def test_old_v1_state_is_anchored_as_baseline(self):
  delta,_,baseline=snapshot_delta('Need approval to continue',{'source':'screen','snapshot_hash':'older'})
  self.assertTrue(baseline);self.assertIn('approval',delta)

class Native:
 def __init__(self):self.wait=None
 def call(self,cmd,flags=()):
  meta={'handle':'t','incarnationId':'i','connected':True,'tabId':'a','leafId':'b','agentWait':self.wait}
  if cmd==('terminal','list'):data={'terminals':[meta],'totalCount':1,'truncated':False,'hostScope':{'hostIds':['local'],'omittedHostIds':[]}}
  elif cmd==('terminal','show'):data={'terminal':meta}
  elif cmd==('terminal','read'):data={'terminal':{'tail':[],'source':'stream','nextCursor':'1','latestCursor':'1','oldestCursor':'0','limited':False}}
  elif cmd==('worktree','ps'):data={'worktrees':[],'totalCount':0,'truncated':False,'hostScope':{'hostIds':['local'],'omittedHostIds':[]}}
  else:raise ValueError(cmd)
  return {'result':data},1
class MetadataEventTests(unittest.TestCase):
 def test_new_human_wait_emitted_without_text_delta_once(self):
  with tempfile.TemporaryDirectory() as d:
   n=Native();m=Monitor({},d,n);self.assertEqual(m.tick()['events'],[])
   n.wait={'source':'hook','since':1000}
   r=m.tick();self.assertEqual(len(r['events']),1)
   e=json.loads((Path(d)/'events.jsonl').read_text());self.assertTrue(e['baseline_label']['hard_attention']);self.assertFalse(e['existing_observation'])
   self.assertEqual(m.tick()['events'],[])
 def test_distinct_human_waits_each_emit_attention_identical_dedup(self):
  with tempfile.TemporaryDirectory() as d:
   n=Native();m=Monitor({},d,n);m.tick()
   n.wait={'source':'prompt-text','reason':'agent-approval-prompt','since':1000}
   m.tick();m.tick()
   n.wait=None;m.tick()
   n.wait={'source':'prompt-text','reason':'agent-approval-prompt','since':2000}
   m.tick();m.tick()
   alerts=[json.loads(line) for line in (Path(d)/'attention.jsonl').read_text().splitlines()]
   self.assertEqual(len(alerts),2);self.assertNotEqual(alerts[0]['alert_id'],alerts[1]['alert_id'])
 def test_actual_contract_sources(self):
  for source in ('hook','title','prompt-text'):
   result=classify('',{'agentWait':{'source':source,'since':100}},[])
   self.assertTrue(result['hard_attention']);self.assertEqual(result['state'],'waiting_interactive')
  self.assertIsNone(interactive_wait({'kind':'permission','humanOnly':True}))
 def test_missing_since_reoccurrence_after_observed_clear(self):
  with tempfile.TemporaryDirectory() as d:
   n=Native();m=Monitor({},d,n);m.tick()
   n.wait={'source':'hook'};m.tick();m.tick()
   n.wait=None;m.tick()
   n.wait={'source':'hook'};r=m.tick();m.tick()
   self.assertEqual(len((Path(d)/'attention.jsonl').read_text().splitlines()),2)
   self.assertIn('wait_identity_incomplete_between_polls',r['sessions'][0]['gaps'])
 def test_extraneous_poll_fields_do_not_realert_same_wait(self):
  with tempfile.TemporaryDirectory() as d:
   n=Native();m=Monitor({},d,n);m.tick()
   n.wait={'source':'hook','since':1000,'extraUpdatedAt':1};m.tick()
   n.wait['extraUpdatedAt']=2;self.assertEqual(m.tick()['events'],[])
if __name__=='__main__':unittest.main()
