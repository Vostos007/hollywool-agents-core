#!/usr/bin/env python3
"""Finite read-only Orca shadow monitor. No sends, acknowledgements or agent launches."""
from __future__ import annotations
import argparse
import concurrent.futures
import fcntl
import difflib
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
from datetime import datetime, timezone

import outbox
from claude_question import question_menu, menu_repaint
from transport_stub import build_transport

META_KEYS = {'handle','incarnationId','worktreeId','worktreePath','branch','tabId','leafId','title','connected','orphaned','writable','lastOutputAt','executionHostId','agentIdentity','agentWait','paneRuntimeId','rendererGraphEpoch','nativeState','nativeUpdatedAt','parentPaneKey'}
ALLOWED_COMMANDS = {('status',),('terminal','list'),('terminal','show'),('terminal','read'),('worktree','ps'),('orchestration','run-list'),('orchestration','run-show'),('orchestration','worker-list'),('orchestration','inbox')}
MAX_OUTPUT = 2_000_000

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',',':')).encode()).hexdigest()

def fact_fingerprint(row):
    """One substantive-fact fingerprint shared by ingest and outbox.
    Read/delivery-only fields (read flag, delivery transport markers) are excluded:
    they never constitute a new fact."""
    return digest({k:row.get(k) for k in ('type','subject','body','payload','reply_to')})

def utc(ts=None):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts or time.time()))

def unwrap(data):
    if not isinstance(data,dict) or data.get('error') or data.get('ok') is False:
        raise ValueError('invalid_or_error_envelope')
    value=data.get('result',data)
    if not isinstance(value,dict): raise ValueError('invalid_result')
    return value

def safe_text(text, limit=2000):
    text=str(text or '')
    text=re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]','',text)
    text=re.sub(r'(?i)\b(?:bearer\s+\S+|(?:[\w-]*(?:key|token|secret|password|credential)[\w-]*)\s*[=:]\s*\S+)','[credential redacted]',text)
    text=re.sub(r'\b(?:sk-[\w-]+|gh[pousr]_[\w]+|xox[baprs]-[\w-]+|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b','[credential redacted]',text)
    text=re.sub(r'\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b','[email redacted]',text)
    text=re.sub(r'https?://[^\s/]+:[^\s/@]+@','https://[userinfo redacted]@',text)
    text=re.sub(r'\+\d[\d\s().-]{8,}\d','[phone redacted]',text)
    return text[-limit:]

def inventory(data):
    value=unwrap(data)
    rows=value.get('terminals')
    if not isinstance(rows,list): raise ValueError('terminal_inventory_schema_unknown')
    out=[{k:v for k,v in row.items() if k in META_KEYS} for row in rows if isinstance(row,dict)]
    host=value.get('hostScope') or {}
    return out, {'listed':len(out),'total':value.get('totalCount'), 'truncated':bool(value.get('truncated')), 'host_scope':host,'complete':value.get('truncated') is False and value.get('totalCount')==len(out) and isinstance(host.get('hostIds'),list) and bool(host.get('hostIds')) and host.get('omittedHostIds')==[]}

def allowed(meta, config):
    handle=meta.get('handle')
    if not handle: return False,'missing_handle'
    if handle in config.get('exclude_handles',[]): return False,'excluded_handle'
    path=str(meta.get('worktreePath') or meta.get('worktreeId') or '').lower()
    for fragment in config.get('exclude_path_fragments',[]):
        if fragment.lower() in path: return False,'excluded_or_unverified_scope'
    permitted=config.get('content_handles')
    if permitted is not None and handle not in permitted: return False,'content_not_verified'
    if not meta.get('incarnationId'): return False,'missing_incarnation'
    if config.get('inbox_only') and config.get('expected_incarnations',{}).get(handle)!=meta.get('incarnationId'):
        return False,'incarnation_not_verified'
    return True,None

def snapshot_delta(text,old):
    """Diff retained screen line hashes, never store raw previous transcript."""
    lines=text.splitlines(); hashes=[digest(line) for line in lines]
    previous=old.get('line_hashes')
    if not isinstance(previous,list):
        return text,hashes,True
    added=[]
    for tag,i,j,k,l in difflib.SequenceMatcher(a=previous,b=hashes,autojunk=False).get_opcodes():
        if tag in ('insert','replace'):added.extend(lines[k:l])
    return '\n'.join(added),hashes,False


def cursor_key(runtime,meta):
    return digest([runtime,meta.get('handle'),meta.get('incarnationId'),'terminal_stream'])

def terminal_delta(data,cursor):
    value=unwrap(data)
    row=value.get('terminal',value)
    if not isinstance(row,dict) or not isinstance(row.get('tail'),list): raise ValueError('terminal_read_schema_unknown')
    if row.get('source') in ('screen','screen-unavailable'): raise ValueError('not_cursor_stream')
    nxt=row.get('nextCursor')
    if nxt is None: raise ValueError('missing_next_cursor')
    gaps=[]
    try:
        if cursor is not None and int(row.get('oldestCursor',0))>int(cursor): gaps.append('retention_gap')
    except (TypeError,ValueError):
        gaps.append('cursor_comparison_unverified')
    if row.get('limited') and str(nxt)!=str(row.get('latestCursor')): gaps.append('backlog_pending')
    text='\n'.join(str(x) for x in row['tail'])
    return text,str(nxt),gaps

def inbox_delta(rows,old,limit):
    seen=old.get('seen',{}); new=[]; new_seen=dict(seen)
    seq=old.get('sequence'); overlap=not old
    maxseq=seq
    for row in rows:
        identity=str(row.get('id') or '')
        if not identity: continue
        try: sequence=int(row.get('sequence'))
        except (TypeError,ValueError): sequence=None
        if identity in seen or sequence is not None and seq is not None and sequence<=seq: overlap=True
        if sequence is not None: maxseq=max(maxseq or sequence,sequence)
        fingerprint=fact_fingerprint(row)
        if seen.get(identity)!=fingerprint: new.append(row)
        new_seen[identity]=fingerprint
    gap=bool(old and len(rows)>=limit and not overlap)
    # Keep enough overlap for the bounded inbox, without unbounded state growth.
    retain={str(r.get('id')):new_seen[str(r.get('id'))] for r in rows if str(r.get('id')) in new_seen}
    return new, {'sequence':maxseq,'seen':retain},gap

def interactive_wait(wait):
    # Orca runtime-terminal-contracts.ts:169-175,339-351. Do not invent kind/humanOnly.
    if not isinstance(wait,dict) or wait.get('source') not in ('hook','prompt-text','title'):
        return None
    signature={'source':wait['source']}
    if isinstance(wait.get('reason'),str):signature['reason']=wait['reason'][:100]
    since=wait.get('since')
    if type(since) in (int,float) and math.isfinite(since) and since>=0:signature['since']=since
    return signature


def classify(text,meta,messages,*,menu_fallback=True):
    types={str(m.get('type') or '') for m in messages if m.get('delivery_contract')!='superseded'}
    wait=meta.get('agentWait')
    wait_info=interactive_wait(wait)
    def result(state,attention=None,hard=False,ambiguous=False):
        return {'state':state,'attention':attention,'hard_attention':hard,'ambiguous':ambiguous}
    if wait_info: return result('waiting_interactive','question',True)
    if 'question' in types or 'decision_gate' in types: return result('waiting','question',True)
    if 'escalation' in types: return result('blocked','blocker',True)
    if 'worker_done' in types: return result('result_observed','result',True)
    if menu_fallback and question_menu(text): return result('possible_question_menu','question',False,True)
    if not text.strip():
        if meta.get('nativeState')=='working' and isinstance(meta.get('nativeUpdatedAt'),(int,float)) and 0 <= time.time()*1000-meta['nativeUpdatedAt'] <= 90000:
            return result('running_reported')
        if meta.get('nativeState')=='done': return result('turn_idle')
        return result('quiet' if meta.get('connected') else 'unknown')
    if re.search(r'(?i)(?:traceback \(most recent call|fatal:|permission denied|rate.?limit|quota exceeded|ошибка доступа|не удалось|\bFAILED\b)',text):
        return result('possible_error','blocker',False,True)
    if re.search(r'(?i)(?:need(?:s)? (?:your )?(?:approval|answer)|waiting for (?:your|human)|жду (?:ответ|решени)|нужн[оа] (?:соглас|ответ))',text):
        return result('possible_wait','question',False,True)
    if re.search(r'(?i)(?:\b(?:building|compiling|running tests|tests? passed)\b|\b\d+/\d+\b|запускаю тест|тесты прошли)',text):
        return result('activity_observed')
    return result('activity_observed',None,False,True)

class State:
    def __init__(self,path):
        self.path=Path(path)
        try:
            self.data=json.loads(self.path.read_text())
            if not isinstance(self.data,dict): raise ValueError('bad_state')
        except FileNotFoundError:
            self.data={'version':1,'sources':{},'inboxes':{},'alerts':{},'tick':0}
        # Corrupt state must not silently lose cursor continuity.
    def save(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        fd,name=tempfile.mkstemp(prefix='.state-',dir=self.path.parent)
        try:
            with os.fdopen(fd,'w') as f:
                json.dump(self.data,f,ensure_ascii=False); f.flush(); os.fsync(f.fileno())
            os.chmod(name,0o600); os.replace(name,self.path)
        finally:
            if os.path.exists(name): os.unlink(name)

def append(path,record):
    path=Path(path)
    if path.exists() and path.stat().st_size:
        with path.open('rb') as previous:
            previous.seek(-1,2); partial=previous.read(1)!=b'\n'
        if partial:
            with path.open('ab') as repair: repair.write(b'\n'); repair.flush(); os.fsync(repair.fileno())
    with path.open('a',encoding='utf-8') as f:
        f.write(json.dumps(record,ensure_ascii=False)+'\n'); f.flush(); os.fsync(f.fileno())

class EventLog:
    """Recover durable IDs so a crash before cursor checkpoint cannot repeat an event."""
    def __init__(self,path,key):
        self.path=Path(path); self.key=key; self.seen=set(); self.rows=[]
        if self.path.exists():
            with self.path.open() as stream:
                for line in stream:
                    try: row=json.loads(line)
                    except json.JSONDecodeError: continue
                    if isinstance(row,dict) and row.get(key):
                        self.seen.add(row[key]); self.rows.append(row)
    def emit(self,row):
        if row[self.key] in self.seen: return False
        append(self.path,row); self.seen.add(row[self.key]); self.rows.append(row); return True


class FactStore:
    """One transactional local store: event + pending attention + source checkpoint
    committed as a single fsynced JSONL line. events.jsonl/attention.jsonl are
    projections rebuilt from this journal after a crash (process crash only:
    no parent-dir fsync, power loss is NOT proven)."""
    def __init__(self,path):
        self.path=Path(path); self.seen=set(); self.rows=[]
        if self.path.exists():
            with self.path.open() as stream:
                for line in stream:
                    try: row=json.loads(line)
                    except json.JSONDecodeError: continue
                    if isinstance(row,dict) and row.get('tx_id'):
                        self.seen.add(row['tx_id']); self.rows.append(row)
    def commit(self,tx):
        if tx['tx_id'] in self.seen: return False
        append(self.path,tx); self.seen.add(tx['tx_id']); self.rows.append(tx); return True


def atomic_json(path,data):
    state=State.__new__(State); state.path=Path(path); state.data=data; state.save()


class Native:
    def __init__(self, executable, cwd): self.executable=executable; self.cwd=cwd
    def call(self,command,flags=(),timeout=8):
        if tuple(command) not in ALLOWED_COMMANDS: raise ValueError('command_not_read_allowlisted')
        started=time.monotonic()
        try:
            p=subprocess.run([self.executable,*command,*flags,'--json'],cwd=self.cwd,capture_output=True,text=True,timeout=timeout)
        except subprocess.TimeoutExpired as exc: raise ValueError('native_timeout') from exc
        if p.returncode: raise ValueError('native_failed_rc_'+str(p.returncode))
        if len(p.stdout)>MAX_OUTPUT: raise ValueError('native_output_cap')
        try: data=json.loads(p.stdout)
        except json.JSONDecodeError as exc: raise ValueError('native_invalid_json') from exc
        unwrap(data)
        return data, round((time.monotonic()-started)*1000,2)

class BudgetExhausted(Exception):
    """The shared tick budget ran out: stop reading, mark the rest unknown (B6)."""


class Monitor:
    def __init__(self,config,state_dir,native):
        self.config=config; self.root=Path(state_dir); self.native=native
        if 'inbox_only' in config and type(config['inbox_only']) is not bool:
            raise ValueError('inbox_only_must_be_boolean')
        if config.get('inbox_only'):
            for key in ('content_handles','inbox_handles'):
                values=config.get(key)
                if not isinstance(values,list) or not values or any(not isinstance(v,str) or not v for v in values):
                    raise ValueError('inbox_only_requires_explicit_nonempty_allowlists')
            if not set(config['inbox_handles']).issubset(config['content_handles']):
                raise ValueError('inbox_handles_outside_positive_allowlist')
            expected=config.get('expected_incarnations')
            if not isinstance(expected,dict) or any(not isinstance(expected.get(handle),str) or not expected[handle] for handle in config['content_handles']):
                raise ValueError('inbox_only_requires_pinned_incarnations')
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.state=State(self.root/'state.json')
        self.runtime=config.get('runtime_id','unverified')
        self.allowed_senders=set()
        self.events=EventLog(self.root/'events.jsonl','event_id')
        self.attention=EventLog(self.root/'attention.jsonl','alert_id')
        # One transactional store for event + pending attention + checkpoint.
        self.facts=FactStore(self.root/'facts.jsonl')
        # Transport adapter seam: always disabled in this lane; no sends, no ACKs.
        self.transport=build_transport(config)
        # stdout is a notification, never evidence of consumer receipt.
        self.on_pending=None
        self._notified=set()
        self._notification_last={}
        self._notification_cursor=0
        self._notification_budget=0
        self.state.data.setdefault('pending',{})
        self.state.data.setdefault('alerts',{})
        self._replay_facts()
        self._recover()
        self._ckpt_seq=int(self.state.data.get('checkpoint_seq') or 0)
    def _replay_facts(self):
        """Journal is the transactional store; the two JSONLs are projections.
        After a crash between commit and projection write, replay restores them
        idempotently (EventLog dedup by durable ID)."""
        for tx in self.facts.rows:
            event=tx.get('event') or {}; attention=tx.get('attention')
            if event: self.events.emit(event)
            for item in tx.get('attentions', [attention] if attention else []):
                self.attention.emit(item)
    def _recover(self):
        """Rebuild checkpoints and pending attention from durable logs after a crash.
        Process-crash recovery only: state.save does not fsync the parent directory
        after replace, so this is NOT a power-loss guarantee."""
        data=self.state.data
        mark=float(data.get('checkpoint_at') or 0)
        mseq=int(data.get('checkpoint_seq') or 0)
        for row in self.events.rows:
            ck=row.get('checkpoint') if isinstance(row,dict) else None
            if not isinstance(ck,dict): continue
            seq=int(ck.get('seq') or 0); at=float(ck.get('at') or 0)
            # P1.1: checkpoint order by write sequence, not one at=now per tick —
            # several sources change within the same tick and each commit must count.
            if seq:
                if seq<=mseq: continue
            elif at<=mark:
                continue
            for src_key,src in (ck.get('sources') or {}).items():
                current=data['sources'].get(src_key) or {}
                if float(src.get('updated_epoch') or 0)>=float(current.get('updated_epoch') or 0): data['sources'][src_key]=src
            for box_key,box in (ck.get('inboxes') or {}).items(): data['inboxes'][box_key]=box
            if seq: mseq=seq
            else: mark=at
            data['checkpoint_seq']=mseq; data['checkpoint_at']=max(mark,float(ck.get('at') or 0))
        rows_by_q = {}
        for row in self.attention.rows:
            qid = row.get('question_id')
            if qid: rows_by_q.setdefault(qid, []).append(row)
        for qid, rws in rows_by_q.items():
            # Rebuild from the LAST row per question (newest effect), then merge the
            # saved state: state was written after these rows, so it is never a
            # downgrade — same effect keeps its later stage/progress; a different
            # saved effect wins only when the log has no row newer than it (P1.1).
            latest = rws[-1]
            entry = {'question_id': qid, 'effect_id': latest.get('alert_id'), 'kind': latest.get('attention'), 'handle': latest.get('handle'), 'stage': latest.get('stage') or 'detected', 'attempts': int(latest.get('attempts') or 0), 'transport_retries': int(latest.get('transport_retries') or 0), 'history': latest.get('history') or [], 'effects': int(latest.get('effects') or 1), 'existing_observation': bool(latest.get('existing_observation')), 'timestamps': latest.get('timestamps') or {'detected_at': latest.get('detected_at')}, 'owner': latest.get('owner'), 'generation': latest.get('generation')}
            saved = data['pending'].get(qid)
            if saved is not None:
                if saved.get('effect_id') == entry['effect_id']:
                    if outbox.STAGE_INDEX.get(saved.get('stage'), 0) >= outbox.STAGE_INDEX.get(entry['stage'], 0):
                        entry = {**entry, **saved}
                    else:
                        entry = {**saved, **entry}
                else:
                    last_saved = max(((i for i, r in enumerate(rws) if r.get('alert_id') == saved.get('effect_id'))), default=-1)
                    if last_saved == -1:
                        entry = saved  # no log evidence newer than the saved effect
            data['pending'][qid] = entry
        # An event fsynced but whose attention row never landed (crash between the
        # two appends) is recovered as pending attention of the same effect.
        alerted={row.get('event_id') for row in self.attention.rows}
        for row in self.events.rows:
            if not isinstance(row,dict) or not row.get('effect_id') or row.get('event_id') in alerted: continue
            label=row.get('baseline_label') or {}
            if not label.get('attention') or row.get('attention_partitioned'): continue
            if data['pending'].get(row['question_id']): continue  # recovered entry is at least as new as this event
            entry=outbox.new_entry(row['question_id'],row['effect_id'],label['attention'],row.get('handle'),row.get('detected_at'),row.get('existing_observation'))
            self.attention.emit({'alert_id':row['effect_id'],'question_id':row['question_id'],'event_id':row['event_id'],'detected_at':row.get('detected_at'),'handle':row.get('handle'),'attention':label['attention'],'existing_observation':row.get('existing_observation'),'hard_attention':label.get('hard_attention'),'resolution':'unverified' if row.get('existing_observation') else None,'action_receipt':None,'stage':entry['stage'],'attempts':entry['attempts'],'effects':entry['effects'],'timestamps':entry['timestamps'],'owner':None,'generation':None})
            data['pending'][row['question_id']]=entry
    def _remain(self,deadline):
        """Native-call timeout never exceeds the remaining tick budget (B4/B6)."""
        return min(8.0,deadline-time.monotonic()) if deadline is not None else 8.0
    def _check(self,deadline):
        if deadline is not None and time.monotonic()>=deadline: raise BudgetExhausted()
    def _native_call(self,command,flags=(),timeout=None,deadline=None):
        """Deadline-aware native call. Natives without a timeout parameter
        (test fakes, older adapters) are called without it instead of failing."""
        if self.config.get('inbox_only') and command in (('terminal','read'),('terminal','show')):
            raise ValueError('terminal_content_disabled')
        self._check(deadline)
        if deadline is not None: timeout=self._remain(deadline)
        if timeout is None: return self.native.call(command,flags)
        try:
            return self.native.call(command,flags,timeout=timeout)
        except TypeError:
            return self.native.call(command,flags)
    def collect(self,meta,terminal=True,deadline=None):
        inbox_only=self.config.get('inbox_only',False)
        if inbox_only:
            if not allowed(meta,self.config)[0] or meta.get('handle') not in self.config['inbox_handles']:
                raise ValueError('inbox_recipient_not_current')
            terminal=False
        start=time.monotonic(); handle=meta['handle']; key=cursor_key(self.runtime,meta)
        old=self.state.data['sources'].get(key,{})
        # terminal=False: the terminal stream is in backoff/skipped — an explicit
        # unknown, while the independent terminal/Run inbox of the same handle is
        # still polled so its messages are never lost (P1.4).
        result={'handle':handle,'incarnation':meta.get('incarnationId'),'source_key':key,'coverage':'read' if terminal else 'backoff','read_ms':0,'gaps':[] if terminal else ['read_error_backoff'],'meta':meta,'text':'','messages':[]}
        if inbox_only:
            result.update(coverage='inbox_only',gaps=['terminal_content_disabled'])
        # A new source is first anchored at retained latest; historical tail is a baseline, not a new event.
        cursor=old.get('cursor') if old.get('source')!='screen' else None; flags=['--terminal',handle,'--limit',str(self.config.get('line_limit',200))]
        if cursor is not None: flags+=['--cursor',str(cursor)]
        if terminal:
            try:
                self._check(deadline)
                shown,_=self._native_call(('terminal','show'),['--terminal',handle],deadline=deadline)
                current=unwrap(shown).get('terminal',{})
                if current.get('handle')!=handle or current.get('incarnationId')!=meta.get('incarnationId'): raise ValueError('identity_changed')
                result['meta']={**meta,**{k:v for k,v in current.items() if k in META_KEYS}}
                self._check(deadline)
                data,_=self._native_call(('terminal','read'),flags,deadline=deadline)
                row=unwrap(data).get('terminal',{})
                source=row.get('source','unverified_stream')
                if source=='screen':
                    if not isinstance(row.get('tail'),list): raise ValueError('screen_schema_unknown')
                    text='\n'.join(str(x) for x in row['tail']); fingerprint=digest(text)
                    result['question_menu']=question_menu(text)
                    result['screen_empty']=not text.strip()
                    nxt=None; gaps=['snapshot_only_no_full_transcript']
                    text,line_hashes,baseline=snapshot_delta(text,old)
                    result.update(source='screen',snapshot_hash=fingerprint,line_hashes=line_hashes,baseline=baseline)
                else:
                    text,nxt,gaps=terminal_delta(data,cursor)
                    result.update(source=source,baseline=not old)
                if old.get('source') and old['source']!=source:
                    gaps.append('source_changed'); result['baseline']=True
                self._check(deadline)
                after,_=self._native_call(('terminal','show'),['--terminal',handle],deadline=deadline)
                after=unwrap(after).get('terminal',{})
                if after.get('handle')!=handle or after.get('incarnationId')!=meta.get('incarnationId'): raise ValueError('identity_changed_during_read')
                result.update(text=safe_text(text,limit=MAX_OUTPUT),cursor=nxt,gaps=gaps)
                if len(text)>MAX_OUTPUT: result['gaps'].append('text_truncated_to_cap')  # never silent
                if len(text)>8000: result['gaps'].append('stored_excerpt_truncated_full_input_classified')
            except BudgetExhausted:
                # Tick budget gone: whatever was not fully verified stays unread —
                # the cursor is not advanced and the source is an explicit unknown (B6).
                result['coverage']='unknown'; result['gaps'].append('tick_budget_exhausted')
            except Exception as exc:
                result.update(coverage='unknown',gaps=[str(exc)[:120]])
                # Read errors back off per source instead of hammering a failing stream.
                src=self.state.data['sources'].get(key) or {}
                errors=int(src.get('error_count') or 0)+1
                src.update(error_count=errors,backoff_until=time.time()+min(float(self.config.get('backoff_base_seconds',30))*(2**(errors-1)),float(self.config.get('backoff_max_seconds',900))))
                self.state.data['sources'][key]=src
        # Terminal and Run mailboxes are independent sources, never alternatives:
        # they are read regardless of terminal coverage (read/unknown/backoff).
        result['inboxes']=[]
        if handle in self.config.get('inbox_handles',[]):
            binding=self.config.get('run_bindings',{}).get(handle)
            sources=[('terminal',handle,key,None)]
            if binding:
                recipient='run:'+binding['run_id']
                sources.append(('run',recipient,digest([self.runtime,recipient,binding['generation'],'inbox']),binding))
            for kind,recipient,inbox_key,binding in sources:
                box={'kind':kind,'recipient':recipient,'key':inbox_key,'gaps':[],'messages':[]}
                try:
                    self._check(deadline)
                    limit=self.config.get('inbox_limit',100)
                    if binding:
                        run=unwrap(self._native_call(('orchestration','run-show'),['--id',binding['run_id']],deadline=deadline)[0]).get('run',{})
                        if run.get('id')!=binding['run_id'] or run.get('coordinator_handle')!=handle or run.get('consumer_generation')!=binding['generation']:
                            raise ValueError('run_owner_or_generation_changed')
                    self._check(deadline)
                    if inbox_only:
                        before,_=inventory(self._native_call(('terminal','list'),['--limit','1000'],deadline=deadline)[0])
                        before=next((row for row in before if row.get('handle')==handle),{})
                        if not allowed(before,self.config)[0]:
                            raise ValueError('terminal_identity_changed_before_inbox')
                    data,_=self._native_call(('orchestration','inbox'),['--terminal',recipient,'--limit',str(limit)],deadline=deadline)
                    rows=unwrap(data).get('messages')
                    if inbox_only:
                        listed,_=inventory(self._native_call(('terminal','list'),['--limit','1000'],deadline=deadline)[0])
                        confirmed_terminal=next((row for row in listed if row.get('handle')==handle),{})
                    else:
                        confirmed_terminal=unwrap(self._native_call(('terminal','show'),['--terminal',handle],deadline=deadline)[0]).get('terminal',{})
                    if confirmed_terminal.get('handle')!=handle or confirmed_terminal.get('incarnationId')!=meta.get('incarnationId'):
                        raise ValueError('terminal_identity_changed_during_inbox')
                    self._check(deadline)
                    if binding:
                        confirmed=unwrap(self._native_call(('orchestration','run-show'),['--id',binding['run_id']],deadline=deadline)[0]).get('run',{})
                        if confirmed.get('id')!=binding['run_id'] or confirmed.get('coordinator_handle')!=handle or confirmed.get('consumer_generation')!=binding['generation']:
                            raise ValueError('run_owner_changed_during_inbox')
                    if not isinstance(rows,list):raise ValueError('inbox_schema_unknown')
                    oldin=self.state.data['inboxes'].get(inbox_key,{})
                    new,newstate,gap=inbox_delta(rows,oldin,limit)
                    box.update(state=newstate,window_count=len(rows),baseline=not oldin)
                    box['excluded_messages']=sum(r.get('from_handle') not in self.allowed_senders or r.get('from_handle')==self.config.get('own_sender') for r in new)
                    new=[r for r in new if r.get('from_handle') in self.allowed_senders and r.get('from_handle')!=self.config.get('own_sender') and r.get('delivery_contract')!='superseded']
                    for original in new:
                        bounded={k:(safe_text(v,MAX_OUTPUT) if k in ('body','subject') else v) for k,v in original.items() if k in ('id','type','sequence','created_at','subject','body','read','delivery_contract','reply_to','from_handle','to_handle')}
                        bounded.update(_fact_fingerprint=fact_fingerprint(original),inbox_kind=kind,inbox_recipient=recipient,existing_observation=box['baseline'],body_truncated=len(str(original.get('body') or ''))>MAX_OUTPUT,subject_truncated=len(str(original.get('subject') or ''))>MAX_OUTPUT)
                        if bounded['body_truncated'] or bounded['subject_truncated']:box['gaps'].append('inbox_message_content_truncated')
                        box['messages'].append(bounded)
                    if gap:box['gaps'].append('inbox_window_gap')
                    if not oldin and len(rows)>=limit:box['gaps'].append(kind+'_inbox_initial_history_bounded')
                except BudgetExhausted:
                    box['gaps'].append('tick_budget_exhausted')
                except Exception as exc:box['gaps'].append('inbox_'+str(exc)[:120])
                result['inboxes'].append(box)
                result['gaps'].extend(box['gaps'])
            # Keep compatibility fields for consumers; the full source list is authoritative.
            ready=[box for box in result['inboxes'] if 'state' in box]
            result['inbox_kind']='multiple' if len(ready)>1 else (ready[0]['kind'] if ready else None)
            result['inbox_recipient']=[box['recipient'] for box in ready]
            result['inbox_excluded_messages']=sum(box.get('excluded_messages',0) for box in ready)
            result['messages']=[m for box in ready for m in box['messages']]
            result['inbox_baseline']=bool(result['messages']) and all(m['existing_observation'] for m in result['messages'])
        result['read_ms']=round((time.monotonic()-start)*1000,2)
        return result
    def read_page(self,handle,cursor,lines,timeout=8):
        flags=['--terminal',handle,'--limit',str(int(lines)),'--cursor',str(cursor)]
        data,_=self._native_call(('terminal','read'),flags,timeout=timeout)
        return terminal_delta(data,cursor)
    def catchup(self,results,tick_deadline=None):
        """Bounded fair catch-up: round-robin, one incremental page per source per
        round, a GLOBAL per-tick cap of <=4 pages of <=1000 lines, shared budget
        1 MiB / 6 s, tick deadline counted from the start of the tick. A page is
        accepted only if it fits the remaining byte budget — the cursor never
        passes unread bytes; native calls run on a timeout bounded by the
        remaining budget; any truncation of accumulated text is an explicit gap."""
        max_pages=int(self.config.get('catchup_max_pages_per_tick',4))
        page_lines=min(int(self.config.get('catchup_page_lines',1000)),1000)
        bytes_left=int(self.config.get('catchup_max_bytes',1048576))
        budget_until=time.monotonic()+float(self.config.get('catchup_max_seconds',6.0))
        if tick_deadline is not None: budget_until=min(budget_until,float(tick_deadline))
        pages_left=max_pages
        queue=[r for r in results if r.get('coverage')=='read' and 'backlog_pending' in r['gaps']]
        def remain(): return min(8.0,budget_until-time.monotonic())  # never more than the remaining budget (B4)
        while queue:
            if time.monotonic()>=budget_until:
                for r in queue: r['gaps'].append('catchup_budget_exhausted')
                break
            if pages_left<=0:
                for r in queue: r['gaps'].append('catchup_page_cap_reached')
                break
            result=queue.pop(0)
            pages_left-=1  # every read ATTEMPT consumes the shared per-tick read budget (B5)
            try:
                text,nxt,gaps=self.read_page(result['handle'],result['cursor'],page_lines,timeout=remain())
            except Exception as exc:
                result['gaps'].append('catchup_'+str(exc)[:80]); continue
            if nxt is None or str(nxt)==str(result['cursor']):
                result['gaps'].append('catchup_no_progress'); continue
            if 'retention_gap' in gaps:
                result['gaps'].append('retention_gap'); result['retention_window']='unknown'; continue
            size=len(text.encode('utf-8','replace'))
            if size>bytes_left:
                # The page does not fit the remaining byte budget: NOT accepted, the
                # cursor stays before it — the bytes are never silently skipped.
                result['gaps'].append('catchup_page_over_byte_budget'); result['gaps'].append('catchup_budget_exhausted'); continue
            if time.monotonic()>=budget_until:
                result['gaps'].append('catchup_budget_exhausted')
                break  # no identity verification: do not accept this page or cursor
            if result.get('incarnation') is not None:
                try:
                    shown,_=self._native_call(('terminal','show'),['--terminal',result['handle']],deadline=budget_until)
                    current=unwrap(shown).get('terminal',{})
                    if current.get('incarnationId')!=result['incarnation']:
                        result['gaps'].append('catchup_identity_changed'); continue
                except Exception as exc:
                    result['gaps'].append('catchup_'+str(exc)[:80]); continue
            bytes_left-=size
            combined=(result['text']+'\n'+text) if result['text'] else text
            result['text']=safe_text(combined,limit=MAX_OUTPUT)
            if len(combined)>len(result['text']): result['gaps'].append('catchup_text_head_truncated')  # never silent
            result['cursor']=nxt
            result['catchup_pages']=result.get('catchup_pages',0)+1
            if 'backlog_pending' in gaps:
                queue.append(result)
            else:
                result['gaps']=[g for g in result['gaps'] if g!='backlog_pending']
    def enqueue(self,question_id,owner,generation):
        """Outbox API for a future transport adapter (disabled in this lane)."""
        entry=self.state.data['pending'].get(question_id)
        if not entry: return None
        if entry['stage']=='resolved': raise ValueError('cannot_enqueue_resolved_effect')
        entry=outbox.bind_owner(entry,owner,generation)
        entry['attempts']=int(entry.get('attempts') or 0)+1
        entry,_=outbox.advance(entry,'enqueued',utc())
        self.state.data['pending'][question_id]=entry; self.state.save()
        return entry
    def redeliver(self,question_id):
        entry=self.state.data['pending'].get(question_id)
        if not entry: return None
        cap=int(self.config.get('outbox_max_attempts',5))
        if int(entry.get('transport_retries') or 0)>=cap:
            # Bounded backoff: stop retrying, stay unresolved, never a new effect.
            entry={**entry,'delivery':'backoff_capped'}
        else:
            entry=outbox.redeliver(entry)
        self.state.data['pending'][question_id]=entry; self.state.save()
        return entry
    def mark_delivery_unknown(self,question_id,reason='unknown_outcome'):
        entry=self.state.data['pending'].get(question_id)
        if not entry: return None
        entry=outbox.mark_unknown(entry,utc(),reason)
        self.state.data['pending'][question_id]=entry; self.state.save()
        return entry
    def record_receipt(self,receipt):
        for qid,entry in self.state.data['pending'].items():
            if entry.get('effect_id')!=receipt.get('effect_id'): continue
            updated,result=outbox.apply_receipt(entry,receipt)
            if result.get('accepted'): self.state.data['pending'][qid]=updated; self.state.save()
            return {'question_id':qid,**result}
        return {'accepted':False,'reason':'unknown_effect'}
    def record_review(self,question_id,phase):
        entry=self.state.data['pending'].get(question_id)
        if not entry: return None
        entry=outbox.record_review(entry,phase,utc())
        self.state.data['pending'][question_id]=entry; self.state.save()
        return entry
    def mark_launch_failed(self,question_id):
        entry=self.state.data['pending'].get(question_id)
        if not entry: return None
        entry=outbox.mark_launch_failed(entry,utc())
        self.state.data['pending'][question_id]=entry; self.state.save()
        return entry
    def notify_pending(self):
        """Bounded at-least-once notifications for this reader process.

        A callback/print is NOT a receipt. Repeat the same effect within this
        process (default 60s, clamped 30..300s) until verified input_accepted or
        later evidence. A shared per-tick cap and round-robin cursor bound work
        and prevent old unacknowledged effects from starving new pending.
        The reader must durably deduplicate by effect_id before acting. No source
        text, prompts or payloads cross this boundary.
        """
        if not self.on_pending or self._notification_budget<=0: return
        accepted=outbox.STAGE_INDEX['input_accepted']
        by_effect={row['alert_id']:row for row in self.attention.rows}
        events={row['event_id']:row for row in self.events.rows}
        entries=list(self.state.data['pending'].values())
        count=len(entries)
        replay_seconds=max(30.0,min(float(self.config.get('notification_replay_seconds',60)),300.0))
        now=time.monotonic(); start=self._notification_cursor
        for offset in range(count):
            index=(start+offset)%count
            entry=entries[index]
            fx=entry['effect_id']
            if outbox.STAGE_INDEX[entry['stage']]>=accepted: continue
            if fx in self._notified and now-self._notification_last.get(fx,now)<replay_seconds: continue
            row=by_effect.get(fx)
            if not row: continue  # cannot invent event provenance
            event=events.get(row['event_id'])
            if not event: continue
            category=entry['kind'] if entry['kind'] in ('question','blocker','result','synthetic') else 'unknown'
            source=event.get('source') if event.get('source') in ('stream','screen','synthetic') else 'unknown'
            self.on_pending({'event_id':row['event_id'],'effect_id':fx,'category':category,
                             'source':source,'detected_at':entry['timestamps']['detected_at'],
                             'text':'Attention requires review'})
            self._notified.add(fx)
            self._notification_last[fx]=now
            self._notification_cursor=(index+1)%count
            self._notification_budget-=1
            if self._notification_budget<=0: break

    def tick(self):
        start=time.monotonic(); now=time.time(); tickid=self.state.data.get('tick',0)+1
        self._notification_budget=max(1,min(int(self.config.get('notification_limit_per_tick',100)),100))
        self._notified.intersection_update(e['effect_id'] for e in self.state.data['pending'].values())
        self._notification_last={fx:at for fx,at in self._notification_last.items() if fx in self._notified}
        self.notify_pending()
        report={'schema':'orca-shadow-tick.v1','tick':tickid,'observed_at':utc(now),'epoch':now,'coverage':{},'events':[],'errors':[],'mode':'deterministic_shadow','jev_calls':0}
        tick_deadline=start+float(self.config.get('tick_cap_seconds',25.0))  # B6: shared deadline from the start of the tick
        try:
            self._check(tick_deadline)
            data,_=self._native_call(('terminal','list'),['--limit','1000'],deadline=tick_deadline)
            rows,coverage=inventory(data); report['coverage']=coverage
        except Exception as exc:
            report['errors'].append(str(exc)); report['coverage']={'complete':False}; rows=[]
        # The authoritative host status store already exposes metadata; never ingest prompts/tool inputs.
        try:
            self._check(tick_deadline)
            data,_=self._native_call(('worktree','ps'),['--limit','1000'],deadline=tick_deadline)
            w=unwrap(data); worktrees=w.get('worktrees')
            if not isinstance(worktrees,list): raise ValueError('worktree_inventory_schema_unknown')
            status={a.get('paneKey'):{k:v for k,v in a.items() if k in ('state','updatedAt','parentPaneKey','agentType')} for t in worktrees for a in t.get('agents',[]) if isinstance(a,dict)}
            for row in rows:
                a=status.get(str(row.get('tabId'))+':'+str(row.get('leafId')),{})
                row.update(nativeState=a.get('state'),nativeUpdatedAt=a.get('updatedAt'),parentPaneKey=a.get('parentPaneKey'))
            report['worktree_coverage']={'listed':len(worktrees),'total':w.get('totalCount'),'truncated':w.get('truncated'),'host_scope':w.get('hostScope'),'reported_agent_rows':len(status)}
            if w.get('truncated') is not False or w.get('totalCount')!=len(worktrees): report['coverage']['complete']=False
        except Exception as exc:
            report['errors'].append('worktree_'+str(exc)); report['coverage']['complete']=False
        content=[]; backoff_metas=[]; summaries=[]
        for meta in rows:
            yes,reason=allowed(meta,self.config)
            if yes and self.config.get('inbox_only') and meta['handle'] not in self.config['inbox_handles']:
                yes,reason=False,'sender_metadata_only'
            if yes:
                src=self.state.data['sources'].get(cursor_key(self.runtime,meta)) or {}
                if float(src.get('backoff_until') or 0)>now:
                    # Backing off: the terminal stream stays an explicit unknown, but
                    # the independent inboxes of the same handle are still polled (P1.4).
                    backoff_metas.append(meta)
                    continue
                content.append(meta)
            else: summaries.append({'handle':meta.get('handle'),'incarnation':meta.get('incarnationId'),'worktreeId':meta.get('worktreeId'),'content_coverage':reason,'state':'unknown'})
        # P1.4: allowlist by policy from the metadata inventory only — independent of
        # read errors and backoff, so a backing-off sender's question in another inbox still lands.
        self.allowed_senders={m['handle'] for m in rows if allowed(m,self.config)[0]}
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.config.get('workers',4)) as pool:
            results=list(pool.map(lambda meta: self.collect(meta,deadline=tick_deadline),content))
            results+=list(pool.map(lambda meta: self.collect(meta,terminal=False,deadline=tick_deadline),backoff_metas))
        if not self.config.get('inbox_only'):
            self.catchup(results,tick_deadline=tick_deadline)
        for result in results:
            key=result['source_key']; meta=result['meta']; text=result['text']; messages=result['messages']
            previous_source=self.state.data['sources'].get(key,{})
            # Screen deltas omit context: only the verified full snapshot may
            # substantiate a menu; inbox facts retain independent classification.
            label=classify(text+'\n'+'\n'.join(str(m.get('body','')) for m in messages),meta,messages,menu_fallback=result.get('source')!='screen')
            wait_info=interactive_wait(meta.get('agentWait'))
            wait_sequence=previous_source.get('wait_sequence',0) + (1 if wait_info and previous_source.get('wait_present') is not True else 0)
            hard_signal=digest([label['state'],wait_info,wait_sequence if wait_info and 'since' not in wait_info else None]) if wait_info and label['hard_attention'] else None
            hard_changed=bool(hard_signal and hard_signal!=previous_source.get('hard_signal'))
            verified_menu=result.get('coverage')=='read' and 'retention_gap' not in result['gaps']
            menu=(result.get('question_menu') if result.get('source')=='screen' else question_menu(text)) if verified_menu else None
            menu_sequence=int(previous_source.get('menu_sequence') or 0)
            menu_active=bool(previous_source.get('menu_active'))
            menu_fp=previous_source.get('menu_fingerprint')
            menu_wait=previous_source.get('menu_wait_signal')
            menu_wait_key=digest(wait_info['since']) if wait_info and 'since' in wait_info else None
            if menu:
                if not menu_active or menu_fp!=menu['fingerprint'] or (menu_wait_key and menu_wait and menu_wait_key!=menu_wait):
                    menu_sequence+=1
                menu_fp=menu['fingerprint']; menu_active=True
                if not label['attention']:
                    label={'state':'possible_question_menu','attention':'question','hard_attention':False,'ambiguous':True}
            elif wait_info and menu_active:
                if menu_wait_key and menu_wait and menu_wait_key!=menu_wait: menu_sequence+=1
            elif verified_menu and (result.get('screen_empty') or (text.strip() and not menu_repaint(text))):
                menu_active=False; menu_fp=None; menu_wait=None
            if menu_active and menu_wait_key: menu_wait=menu_wait_key
            menu_observed=bool(menu_active and menu_fp and (menu or wait_info))
            menu_qid=digest([key,'claude-question-menu',menu_fp,menu_sequence]) if menu_observed else None
            menu_effect=digest([menu_qid,menu_fp]) if menu_observed else None
            is_baseline=bool((result.get('baseline') or result.get('inbox_baseline')) and not (text.strip() and not result.get('baseline') or any(not m['existing_observation'] for m in messages) or hard_changed and previous_source))
            if is_baseline and label['attention']:
                label={**label,'existing_observation':True,'resolution':'unverified','hard_attention':False}
            if is_baseline and not label['attention']:
                label={**label,'ambiguous':False,'existing_observation':True}
            if wait_info and 'since' not in wait_info: result['gaps'].append('wait_identity_incomplete_between_polls')
            if 'retention_gap' in result['gaps'] and not is_baseline:
                # A retention gap means unobserved terminal content passed: the lost
                # terminal window is an explicit unknown and never classified. Inbox
                # facts read in the same tick are independent observations and must
                # still raise attention (P1.3).
                result['retention_window']='unknown'
                label=classify('',meta,messages) if (messages or wait_info) and not any('identity_changed' in gap for gap in result['gaps']) else None
                if not (label and label.get('attention')):
                    label={'state':'unknown','attention':None,'hard_attention':False,'ambiguous':False}
            elif result['coverage'] in ('unknown','backoff'):
                # Terminal stream unverified (read error or backoff): explicit unknown,
                # never classified — but independently read inbox facts of the same
                # handle are observations of their own channel and must still raise
                # attention (P1.4/B1).
                label=classify('',meta,messages) if (messages or wait_info) and not any('identity_changed' in gap for gap in result['gaps']) else None
                if not (label and label.get('attention')):
                    label={'state':'unknown','attention':None,'hard_attention':False,'ambiguous':False}
            if result['coverage']=='read': self.state.data['sources'][key]={'cursor':result.get('cursor'),'source':result.get('source'),'snapshot_hash':result.get('snapshot_hash'),'line_hashes':result.get('line_hashes'),'hard_signal':hard_signal,'wait_sequence':wait_sequence,'wait_present':bool(wait_info),'menu_active':menu_active,'menu_fingerprint':menu_fp,'menu_sequence':menu_sequence,'menu_wait_signal':menu_wait,'updated_at':utc(now),'updated_epoch':now,'handle':result['handle'],'error_count':0,'backoff_until':0}
            for box in result.get('inboxes',[]):
                if 'state' in box:self.state.data['inboxes'][box['key']]=box['state']
            summary={'handle':result['handle'],'incarnation':result['incarnation'],'content_coverage':result['coverage'],'gaps':result['gaps'],'read_ms':result['read_ms'],'inbox_kind':result.get('inbox_kind'),'inbox_recipient':result.get('inbox_recipient'),'inboxes':[{k:v for k,v in b.items() if k not in ('state','messages')} for b in result.get('inboxes',[])],'inbox_excluded_messages':result.get('inbox_excluded_messages'),**label,**({'full_transcript':'unknown'} if result.get('source')=='screen' else {}),**({'retention_window':'unknown'} if result.get('retention_window') else {}),**({'catchup_pages':result['catchup_pages']} if result.get('catchup_pages') else {})}
            summaries.append(summary)
            changed=bool(text.strip() and not result.get('baseline') or messages and not result.get('inbox_baseline') or hard_changed and not is_baseline)
            if changed or is_baseline and label['attention']:
                # Stable question identity + one substantive-fact effect id: a changed body
                # on the same message id is a new effect on the same question; an identical
                # wait never duplicates.
                questionid=digest([key,label['attention'],wait_info,[str(r.get('id')) for r in messages]]) if label['attention'] else None
                # Soft facts (no hard wait/message signal) are substantiated by the
                # terminal text itself: changed text -> new effect, identical text
                # (repaint) -> same effect (P1.2). Hard facts keep wait/message identity.
                soft_fact=digest(text) if label['attention'] and not label['hard_attention'] else None
                effectid=digest([questionid,hard_signal,soft_fact,[(str(r.get('id')),r['_fact_fingerprint']) for r in messages]]) if label['attention'] else None
                if menu_observed and label['attention']=='question':
                    questionid=menu_qid; effectid=menu_effect
                # One transactional store: event + pending attention + checkpoint in a
                # single fsynced journal line (FactStore). Projections (events/attention
                # JSONL) and the end-of-tick state.save follow; any crash boundary is
                # reconciled by replay (_replay_facts) and _recover().
                self._ckpt_seq+=1  # P1.1: monotonic write order for tick checkpoints
                checkpoint={'seq':self._ckpt_seq,'at':now,'sources':{k:v for k,v in self.state.data['sources'].items()} if self.state.data['sources'].get(key) else {},'inboxes':{box['key']:box['state'] for box in result.get('inboxes',[]) if 'state' in box}}
                event={'event_id':digest([key,result.get('cursor'),result.get('snapshot_hash'),hard_signal,[(r.get('id'),digest(r)) for r in messages]]),'detected_at':utc(now),'detected_epoch':now,'source_key':key,'handle':result['handle'],'incarnation':result['incarnation'],'terminal_cursor':result.get('cursor'),'source':result.get('source'),'inbox_kind':result.get('inbox_kind'),'inbox_recipient':result.get('inbox_recipient'),'excerpt':None,'text_sha256':digest(text),'text_chars':len(text),'excerpt_truncated':len(text)>8000,'messages':[{k:v for k,v in m.items() if k not in ('body','subject')} for m in messages],'existing_observation':is_baseline,'gaps':result['gaps'],'baseline_label':label,'jev_label':None,'detector_version':'3.1-patch1','question_id':questionid,'effect_id':effectid,'checkpoint':checkpoint}
                if menu_observed: event['event_id']=digest([event['event_id'],menu_qid,menu_effect])
                # A poll is one transaction: committing the shared checkpoint must
                # never omit another question from the same poll. Keep the legacy
                # single-question IDs; each inbox fact has its own pending entry.
                observations=[(questionid,effectid,label,is_baseline)]
                if messages:
                    event['attention_partitioned']=True
                    observations=[]
                    for message in messages:
                        item_label=classify(str(message.get('body') or ''),{**meta,'agentWait':None},[message])
                        if not item_label['attention']: continue
                        item_baseline=bool(message['existing_observation'])
                        qid=digest([key,item_label['attention'],None,[str(message.get('id'))]])
                        # Keep a pre-upgrade single-question ID, including a wait
                        # coupled to that question. Never rewrite existing records.
                        for previous in reversed(self.events.rows):
                            old_messages=previous.get('messages') or []
                            if (previous.get('source_key')==key and len(old_messages)==1
                                and str(old_messages[0].get('id'))==str(message.get('id'))
                                and previous.get('question_id') in self.state.data['pending']
                                and self.state.data['pending'][previous['question_id']]['kind']==item_label['attention']):
                                qid=previous['question_id']; break
                        fx=digest([qid,None,None,[(str(message.get('id')),message['_fact_fingerprint'])]])
                        observations.append((qid,fx,item_label,item_baseline))
                    # A terminal wait/error is independent of inbox questions.
                    # Never substantiate terminal content through a known gap.
                    terminal_label=classify(text,meta,[],menu_fallback=result.get('source')!='screen')
                    if menu and not terminal_label['attention']:
                        terminal_label={'state':'possible_question_menu','attention':'question','hard_attention':False,'ambiguous':True}
                    if result['coverage']!='read' or 'retention_gap' in result['gaps']:
                        terminal_label=classify('',meta,[]) if wait_info else {'attention':None}
                    if terminal_label['attention']:
                        terminal_baseline=bool(result.get('baseline'))
                        qid=digest([key,terminal_label['attention'],wait_info,[]])
                        soft=digest(text) if not terminal_label['hard_attention'] else None
                        fx=digest([qid,hard_signal,soft,[]])
                        if menu_observed and terminal_label['attention']=='question': qid,fx=menu_qid,menu_effect
                        observations.append((qid,fx,terminal_label,terminal_baseline))
                attention_rows=[]; entries={}
                for qid,fx,item_label,item_baseline in observations:
                    if not item_label['attention']: continue
                    entry=self.state.data['pending'].get(qid)
                    if entry is None:
                        entry=outbox.new_entry(qid,fx,item_label['attention'],result['handle'],utc(now),item_baseline)
                    elif entry.get('effect_id')!=fx:
                        entry=outbox.update_effect(entry,fx,utc(now))
                    else:
                        continue
                    entries[qid]=entry
                    attention_rows.append({'alert_id':fx,'question_id':qid,'event_id':event['event_id'],'detected_at':utc(now),'handle':result['handle'],'attention':item_label['attention'],'existing_observation':item_baseline,'hard_attention':item_label['hard_attention'],'resolution':'unverified' if item_baseline else None,'action_receipt':None,'stage':entry['stage'],'attempts':entry['attempts'],'transport_retries':entry.get('transport_retries') or 0,'history':entry.get('history') or [],'effects':entry['effects'],'timestamps':entry['timestamps'],'owner':entry.get('owner'),'generation':entry.get('generation')})
                tx={'tx_id':digest(['tx',event['event_id']]),'event':event,'attention':attention_rows[0] if len(attention_rows)==1 else None}
                if len(attention_rows)>1: tx['attentions']=attention_rows
                if self.facts.commit(tx):
                    if self.events.emit(event): report['events'].append(event['event_id'])
                    for attention_row in attention_rows:
                        self.attention.emit(attention_row)
                    self.state.data['pending'].update(entries)
                    for entry in entries.values():
                        self.state.data['alerts'][entry['effect_id']]=utc(now)
            if result['gaps']: report['coverage']['complete']=False
        self.notify_pending()
        report['sessions']=summaries
        report['coverage'].update(metadata_sessions=len(rows),content_allowed=len(content),content_read=sum(r['coverage']=='read' for r in results),content_excluded=len(rows)-len(content),scope='HWwork native Orca terminals; non-terminal Codex sessions not yet verified')
        report['coverage']['message_sources']={'terminal_stream':sum(r.get('source')=='stream' for r in results),'screen_snapshot':sum(r.get('source')=='screen' for r in results),'terminal_inbox_read':sum(b['kind']=='terminal' and 'state' in b for r in results for b in r.get('inboxes',[])),'run_inbox_read':sum(b['kind']=='run' and 'state' in b for r in results for b in r.get('inboxes',[])),'run_inbox_configured':len(self.config.get('run_bindings',{})),'run_mailboxes_outside_allowlist':'unverified','all_messages_complete':False}
        if len(content)!=len(rows): report['coverage']['complete']=False
        report['runtime_ms']=round((time.monotonic()-start)*1000,2)
        self.state.data['tick']=tickid
        self.state.data['checkpoint_at']=now
        self.state.data['checkpoint_seq']=self._ckpt_seq
        self.state.save(); append(self.root/'ticks.jsonl',report)
        atomic_json(self.root/'latest.json',report)
        return report

def parse_deadline_utc(text):
    """C1: parse an ISO UTC deadline (e.g. 2026-10-14T05:00:00Z) to epoch seconds."""
    try: moment=datetime.fromisoformat(str(text).replace('Z','+00:00'))
    except ValueError: raise SystemExit('bad --deadline-utc: ISO UTC expected (e.g. 2026-10-14T05:00:00Z)')
    if moment.tzinfo is None: moment=moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()

def resolve_deadline(deadline_utc,duration,start,now_epoch=None):
    """C1: an absolute --deadline-utc lifts the 3h duration cap up to that moment;
    without the flag the old <=3h cap applies. A past deadline refuses at start."""
    now_epoch=time.time() if now_epoch is None else now_epoch
    if deadline_utc:
        end=parse_deadline_utc(deadline_utc)
        if end<=now_epoch: raise SystemExit('--deadline-utc is already in the past')
        return start+max(1.0,end-now_epoch)
    if not 0<duration<=10800: raise SystemExit('duration must be <=3h')
    return start+duration

def inject_synthetic(mon,text):
    """C3: create exactly one synthetic pending (event/effect ids prefixed
    synthetic-, source=synthetic) without reading any inbox and without sending.
    A repeat injection of the same text is a no-op: no second output, no second row."""
    now=time.time(); stamp=utc(now)
    qid='synthetic-'+digest(['synthetic-question',text]); eid='synthetic-'+digest(['synthetic-event',text]); fx='synthetic-'+digest(['synthetic-effect',text])
    entry=mon.state.data['pending'].get(qid)
    if entry and entry.get('effect_id')==fx: return None
    event={'event_id':eid,'detected_at':stamp,'detected_epoch':now,'source':'synthetic','source_key':'synthetic','handle':None,'incarnation':None,'terminal_cursor':None,'inbox_kind':None,'inbox_recipient':None,'excerpt':None,'text_sha256':digest(text),'text_chars':len(text),'excerpt_truncated':False,'messages':[],'existing_observation':False,'gaps':[],'baseline_label':{'state':'synthetic','attention':'synthetic','hard_attention':False,'ambiguous':False},'jev_label':None,'detector_version':'3.1-patch1','question_id':qid,'effect_id':fx,'checkpoint':None}
    entry=outbox.new_entry(qid,fx,'synthetic',None,stamp,False)
    row={'alert_id':fx,'question_id':qid,'event_id':eid,'detected_at':stamp,'handle':None,'attention':'synthetic','existing_observation':False,'hard_attention':False,'resolution':None,'action_receipt':None,'stage':entry['stage'],'attempts':entry['attempts'],'effects':entry['effects'],'timestamps':entry['timestamps'],'owner':None,'generation':None}
    mon.facts.commit({'tx_id':'synthetic-'+fx,'event':event,'attention':row})
    mon.events.emit(event); mon.attention.emit(row)
    mon.state.data['pending'][qid]=entry; mon.state.save()
    if mon.on_pending: mon.on_pending({'event_id':eid,'effect_id':fx,'category':'synthetic','source':'synthetic','detected_at':stamp,'text':'Attention requires review'})
    return fx

def main():
    os.umask(0o077)
    p=argparse.ArgumentParser(); p.add_argument('--config',required=True); p.add_argument('--state-dir',required=True); p.add_argument('--once',action='store_true'); p.add_argument('--duration',type=int,default=10800); p.add_argument('--interval',type=float,default=30); p.add_argument('--deadline-utc',default=None,dest='deadline_utc'); p.add_argument('--inject-synthetic',default=None,dest='inject_synthetic'); p.add_argument('--stdout-pending',action='store_true',help='emit minimal pending notifications for a caller-owned stdout reader')
    args=p.parse_args()
    if args.interval<30: raise SystemExit('interval >=30s required')
    root=Path(args.state_dir); root.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (root/'lock').open('w') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise SystemExit('another monitor owns this state; no overlap')
        cfg=json.loads(Path(args.config).read_text())
        # Operator values may reference the environment (e.g. $ORCA_CLI): the tracked
        # config carries no machine-specific absolute paths. Unset vars stay literal
        # and fail loudly at the first native call.
        cfg={k:(os.path.expandvars(v) if isinstance(v,str) else v) for k,v in cfg.items()}
        mon=Monitor(cfg,root,Native(cfg['orca_cli'],cfg['cwd']))
        if args.stdout_pending:
            mon.on_pending=lambda row: print(json.dumps(row,ensure_ascii=False),flush=True)
        if args.inject_synthetic is not None:  # C3: one synthetic pending; no inbox reads, no sends, exit
            inject_synthetic(mon,args.inject_synthetic); return
        start=time.monotonic(); deadline=resolve_deadline(args.deadline_utc,args.duration,start); schedule=start
        append(root/'lifecycle.jsonl',{'event':'started','at':utc(),'pid':os.getpid(),'duration_seconds':args.duration,'interval_seconds':args.interval,'config_hash':digest(cfg),'shadow':True})
        try:
            while time.monotonic()<deadline:
                mon.tick()  # diagnostics stay in ticks.jsonl/latest.json, never stdout
                if args.once: break
                schedule+=args.interval
                now=time.monotonic()
                if schedule<now:
                    missed=math.floor((now-schedule)/args.interval)+1; schedule+=missed*args.interval
                    append(root/'lifecycle.jsonl',{'event':'skipped_overlapping_ticks','count':missed,'at':utc()})
                time.sleep(max(0,min(schedule,deadline)-time.monotonic()))
        finally:
            append(root/'lifecycle.jsonl',{'event':'stopped','at':utc(),'elapsed_seconds':round(time.monotonic()-start,3)})

if __name__=='__main__': main()
