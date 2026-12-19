#!/usr/bin/env python3
"""Run fake-only upstream suite with fresh HOME/CODEX_HOME and per-test cleanup."""
import argparse,json,os,pathlib,subprocess,tempfile,time
p=argparse.ArgumentParser();p.add_argument('--source',type=pathlib.Path,required=True);p.add_argument('--evidence',type=pathlib.Path,required=True);args=p.parse_args()
root=args.source.resolve();ev=args.evidence.resolve();ev.mkdir(parents=True,exist_ok=True)
test_files=sorted((root/'tests').glob('*.test.mjs'))
case_helper=root/'tests/hw-release-hold/with-case-timeout.mjs'
expected_helper=pathlib.Path(__file__).with_name('with-case-timeout.mjs')
if not case_helper.is_file() or case_helper.read_bytes()!=expected_helper.read_bytes():
 p.error('missing or changed case deadline helper; rebuild the exact fixture export')
if not test_files or any('import test from "./hw-release-hold/with-case-timeout.mjs";' not in f.read_text() for f in test_files):
 p.error('unbounded test import; rebuild the exact fixture export')
sandbox=pathlib.Path(tempfile.mkdtemp(prefix='companion-upstream-fixture-',dir='/tmp'))
for n in ['home','codex','tmp']:(sandbox/n).mkdir()
env={k:os.environ[k] for k in ['PATH','LANG','LC_ALL','TZ'] if k in os.environ}
env.update(HOME=str(sandbox/'home'),CODEX_HOME=str(sandbox/'codex'),TMPDIR=str(sandbox/'tmp'),COMPANION_TEST_SANDBOX=str(sandbox),BUSY_EVIDENCE_DIR=str(ev/'socket'),SOURCE_ROOT=str(root),COMPANION_TEST_JOURNAL=str(ev/'processes.jsonl'))
command=['node','--test','--test-concurrency=1']+[str(x.relative_to(root)) for x in test_files]
started=time.time()
with (ev/'upstream.tap').open('w') as out,(ev/'upstream.stderr').open('w') as err:
 result=subprocess.run(command,cwd=root,env=env,stdout=out,stderr=err)
receipt={'sandbox':str(sandbox),'environment_names':list(env),'credential_environment':False,'provider':'fake executable only','command':command,'suite_exit':result.returncode,'elapsed':time.time()-started,'case_timeout_ms':30000,'file_timeout_ms':None,'requires_external_supervisor':True}
events=[json.loads(line) for line in (ev/'processes.jsonl').read_text().splitlines()] if (ev/'processes.jsonl').exists() else []
starts=[x for x in events if x['event']=='fake-app-server-start']; exits=[x for x in events if x['event']=='fake-app-server-exit']
remaining=[]
for item in starts:
 try:
  stat=pathlib.Path('/proc',str(item['pid']),'stat').read_text().split(') ')[1].split()
  if stat[19]==item['start_ticks']: remaining.append(dict(item,state=stat[0]))
 except FileNotFoundError: pass
exit_code=result.returncode or (1 if remaining else 0)
receipt.update(exit=exit_code,fake_app_server_starts=len(starts),recorded_graceful_exits=len(exits),owned_remaining=remaining)
(ev/'upstream-receipt.json').write_text(json.dumps(receipt,indent=2)+'\n');print(json.dumps(receipt));raise SystemExit(exit_code)
