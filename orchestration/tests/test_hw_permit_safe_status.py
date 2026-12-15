"""Protected C1 mechanism evaluator; stdlib only, never live locks or services."""
import contextlib
import hashlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "hw_permit.py"
ROOT = Path(tempfile.gettempdir())
class SafeStatus(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='c1-eval-', dir=ROOT)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        spec = importlib.util.spec_from_file_location('c1_under_test', SOURCE)
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.m.SLOT_DIR = self.root / 'slots'
        self.m.SLOTS = {'tests':3,'lane':2,'review':1}
        self.m.resources = lambda: dict(available_mb=4000,load1=1.0,cores=16,parent_head_mb=None,cpu_psi=0,mem_ok=True,load_ok=True,cpu_ok=True)
        self.m._alive = lambda pid: pid == 1234
    def write(self, name, data):
        path = self.m.SLOT_DIR / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return path
    def snapshot(self):
        if not self.m.SLOT_DIR.exists(): return {}
        return {str(p.relative_to(self.m.SLOT_DIR)):(p.lstat().st_mode, p.lstat().st_mtime_ns, p.lstat().st_ctime_ns, p.read_bytes() if p.is_file() and not p.is_symlink() else None) for p in self.m.SLOT_DIR.rglob('*')}
    def observe(self):
        out = io.StringIO(); err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = self.m.main(['status','--safe-json'])
        self.assertEqual(result,0)
        self.assertEqual(err.getvalue(),'')
        report = json.loads(out.getvalue())
        self.assertEqual(set(report),{'schema_version','observation_only','occupancy_verified','ownership_verified','resource_semantics','resources','kinds'})
        self.assertEqual(report['resource_semantics'],'legacy_observation_not_effective_capacity')
        self.assertEqual(report['schema_version'],1)
        numeric={'available_mb','load1','cores','parent_head_mb','cpu_psi'}
        boolean={'mem_ok','load_ok','cpu_ok'}
        self.assertEqual(set(report['resources']),numeric|boolean)
        for key,value in report['resources'].items():
            if value is None: continue
            if key in boolean: self.assertIs(type(value),bool)
            else:
                self.assertIn(type(value),(int,float)); self.assertTrue(math.isfinite(value))
        for kind in report['kinds'].values():
            self.assertEqual(set(kind),{'slots','ci_job_slots_annotation','ci_job_slots_scope','held','waiting','reservations','incomplete'})
            self.assertIs(type(kind['slots']),int)
            self.assertTrue(kind['ci_job_slots_annotation'] is None or type(kind['ci_job_slots_annotation']) is int)
            self.assertIn(kind['ci_job_slots_scope'],[None,'repo_limited_any_free_slot'])
            self.assertIs(type(kind['incomplete']),bool)
            for bucket in ['held','waiting','reservations']:
                self.assertIs(type(kind[bucket]),list)
                for record in kind[bucket]:
                    self.assertEqual(set(record),{'slot','pid','process_state','record_state'})
                    self.assertTrue(record['slot'] is None or type(record['slot']) is int)
                    self.assertTrue(record['pid'] is None or (type(record['pid']) is int and record['pid']>0))
                    self.assertIn(record['process_state'],['alive','dead','unknown'])
                    self.assertIn(record['record_state'],['readable','absent','invalid','unreadable'])
        self.assertIs(report['observation_only'],True)
        self.assertIs(report['occupancy_verified'],False)
        self.assertIs(report['ownership_verified'],False)
        self.assertEqual(set(report['kinds']),{'tests','lane','review'})
        return report,out.getvalue()
    def test_absent_inventory_not_created(self):
        report,_ = self.observe()
        self.assertFalse(self.m.SLOT_DIR.exists())
        self.assertEqual(report['kinds']['tests']['ci_job_slots_annotation'],3)
        self.assertEqual(len(report['kinds']['tests']['held']),3)
    def test_no_mutation_and_no_secret(self):
        secret='CANARY_SECRET_TOKEN_314159'
        for name in ['tests-0.json','tests.waiters/w.json','reservations/'+('a'*32)+'.json']:
            self.write(name,dict(pid=1234,slot=0,kind='tests',cmd=secret,token=secret,owner=secret,cwd=secret,started=secret,expires=9999999999,extra={'nested':[secret]}))
        self.write('tests-1.json',dict(pid=4321,cmd=secret))
        malformed=self.m.SLOT_DIR/'tests.waiters/CANARY_SECRET_TOKEN_314159.json'; malformed.write_text('{CANARY_SECRET_TOKEN_314159')
        before=self.snapshot()
        with patch.object(self.m,'_read_holder',side_effect=AssertionError('mutating helper')),patch.object(self.m,'_waiters',side_effect=AssertionError('mutating helper')),patch.object(self.m,'_reservations',side_effect=AssertionError('mutating helper')),patch.object(self.m.fcntl,'flock',side_effect=AssertionError('lock attempt')):
            report,text=self.observe()
        self.assertEqual(before,self.snapshot())
        self.observe()
        self.assertEqual(before,self.snapshot())
        self.assertNotIn(secret,text)
        self.assertTrue(any(r['pid']==1234 for r in report['kinds']['tests']['waiting']))
        self.assertEqual(sum(r['pid']==1234 for r in report['kinds']['tests']['reservations']),1)
        self.assertNotIn('a'*32,text)
        for kind in report['kinds'].values():
            for bucket in ['held','waiting','reservations']:
                for record in kind[bucket]:
                    self.assertEqual(set(record),{'slot','pid','process_state','record_state'})
        self.assertEqual(report['kinds']['tests']['held'][0]['process_state'],'alive')
        self.assertEqual(report['kinds']['tests']['held'][1]['process_state'],'dead')
    def test_malformed_nonobject_and_boolean_pid(self):
        for value in [[],None,'x',42,{'pid':True}]:
            self.write('tests-0.json',value)
            report,_=self.observe()
            self.assertIsNone(report['kinds']['tests']['held'][0]['pid'])
    def test_symlink_and_oversize_are_not_read_as_records(self):
        target=self.root/'outside.json'; target.write_text(json.dumps({'pid':1234,'cmd':'DO_NOT_READ'}))
        self.m.SLOT_DIR.mkdir()
        (self.m.SLOT_DIR/'tests-0.json').symlink_to(target)
        (self.m.SLOT_DIR/'tests-1.json').write_text(' '*20000)
        before=self.snapshot(); report,text=self.observe()
        self.assertEqual(before,self.snapshot())
        self.assertNotIn('DO_NOT_READ',text)
        self.assertIsNone(report['kinds']['tests']['held'][0]['pid'])
        self.assertIsNone(report['kinds']['tests']['held'][1]['pid'])
    def test_inventory_truncation_explicit(self):
        for i in range(257):
            self.write('tests.waiters/%03d.json' % i, {'pid':1234})
        before=self.snapshot(); report,_=self.observe()
        self.assertEqual(before,self.snapshot())
        self.assertIs(report['kinds']['tests']['incomplete'],True)
        self.assertLessEqual(len(report['kinds']['tests']['waiting']),256)
    def test_inaccessible_pid_is_unknown(self):
        self.write('tests-0.json',{'pid':1234})
        with patch.object(self.m,'_alive',side_effect=PermissionError('CANARY_NO_PROC_SECRET')):
            report,text=self.observe()
        self.assertEqual(report['kinds']['tests']['held'][0]['process_state'],'unknown')
        self.assertNotIn('CANARY_NO_PROC_SECRET',text)
    def test_no_commands_or_mutations_called(self):
        self.write('tests-0.json',{'pid':4321})
        before=self.snapshot()
        with patch.object(Path,'unlink',side_effect=AssertionError('unlink')), patch.object(Path,'mkdir',side_effect=AssertionError('mkdir')), patch.object(self.m.subprocess,'run',side_effect=AssertionError('process')):
            self.observe()
        self.assertEqual(before,self.snapshot())
    def test_vanishing_record_and_permission_error_do_not_leak(self):
        target=self.write('tests-0.json',{'pid':1234})
        before=self.snapshot(); original=os.open
        for exception in [FileNotFoundError('CANARY_PATH_SECRET'),PermissionError('CANARY_PATH_SECRET')]:
            def denied(path,*args,**kwargs):
                raise exception
            with patch.object(os,'open',side_effect=denied):
                report,text=self.observe()
            self.assertIsNone(report['kinds']['tests']['held'][0]['pid'])
            self.assertNotIn('CANARY_PATH_SECRET',text)
            self.assertEqual(before,self.snapshot())
    def test_resource_whitelist_and_finiteness(self):
        self.m.resources=lambda: dict(available_mb=float('inf'),load1=float('nan'),cores=True,parent_head_mb=None,cpu_psi='SECRET',mem_ok=True,load_ok=False,cpu_ok=None,cmd='CANARY_RESOURCE_SECRET')
        report,text=self.observe()
        self.assertNotIn('CANARY_RESOURCE_SECRET',text)
        for key in ['available_mb','load1','cores','parent_head_mb','cpu_psi']:
            self.assertIsNone(report['resources'][key])
    def test_consumer_annotation_does_not_hide_simultaneous_slots(self):
        self.m._alive=lambda pid: pid in (1234,5678)
        self.write('tests-0.json',dict(pid=1234,kind='tests',slot=0))
        self.write('tests-1.json',dict(pid=5678,kind='tests',slot=1))
        before=self.snapshot(); report,_=self.observe()
        kind=report['kinds']['tests']
        self.assertEqual(kind['slots'],3)
        self.assertEqual(kind['ci_job_slots_annotation'],3)
        self.assertEqual(kind['ci_job_slots_scope'],'repo_limited_any_free_slot')
        self.assertEqual([r['pid'] for r in kind['held']],[1234,5678,None])
        self.assertEqual([r['process_state'] for r in kind['held']][:2],['alive','alive'])
        for name in ['lane','review']:
            self.assertIsNone(report['kinds'][name]['ci_job_slots_annotation'])
            self.assertIsNone(report['kinds'][name]['ci_job_slots_scope'])
        self.assertEqual(before,self.snapshot())
    def test_oversized_integer_resource_is_unknown(self):
        self.m.resources=lambda: dict(available_mb=10**400,load1=0,cores=16,parent_head_mb=None,cpu_psi=0,mem_ok=True,load_ok=True,cpu_ok=True)
        report,_=self.observe()
        self.assertIsNone(report['resources']['available_mb'])
    def test_mutually_exclusive_flags(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            self.m.main(['status','--json','--safe-json'])
        self.assertEqual(cm.exception.code,2)
    def test_legacy_dispatch_preserved(self):
        with patch.object(self.m,'cmd_status',return_value=0) as old:
            self.assertEqual(self.m.main(['status']),0);old.assert_called_with(json_output=False)
            self.assertEqual(self.m.main(['status','--json']),0);old.assert_called_with(json_output=True)
