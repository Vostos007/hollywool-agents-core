#!/usr/bin/env python3
"""Durable state for the EXISTING caller-owned stdout -> terminal_read route.

Offline helper, not a daemon or transport. The root caller supplies captured
stdout records, acts on new claims, and records its real response reference.
A persisted claim without a response has an unknown action outcome: do not
act again automatically. Reconcile it in the root conversation. No native
send, ACK, credentials, model calls, or scanner-state writes occur here.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re

from scanner_v31 import append

FIELDS = {'event_id', 'effect_id', 'category', 'source', 'detected_at', 'text'}
ID = re.compile(r'(?:synthetic-)?[0-9a-f]{64}\Z')
LABEL = 'Attention requires review'


def stamp():
    return datetime.now(timezone.utc).isoformat()


def validate(row):
    """Only the minimal envelope crosses the source-data boundary."""
    if not isinstance(row, dict) or set(row) != FIELDS:
        raise ValueError('invalid_notification_fields')
    if any(not isinstance(row[k], str) or not ID.fullmatch(row[k]) for k in ('event_id', 'effect_id')):
        raise ValueError('invalid_notification_id')
    if row['category'] not in ('question', 'blocker', 'result', 'synthetic', 'unknown'):
        raise ValueError('invalid_notification_category')
    if row['source'] not in ('stream', 'screen', 'synthetic', 'unknown') or row['text'] != LABEL:
        raise ValueError('invalid_notification_label_or_source')
    if not isinstance(row['detected_at'], str) or len(row['detected_at']) != 20:
        raise ValueError('invalid_notification_timestamp')
    datetime.strptime(row['detected_at'], '%Y-%m-%dT%H:%M:%SZ')
    return dict(row)


class Reader:
    """Single-writer reader journal, separately bound to the current root thread.

    The journal fsyncs before a new claim is returned. A duplicate claim never
    authorizes another action, including after reader restart. Process-crash
    recovery only: parent-directory fsync/power-loss durability is not proven.
    Use as a context manager so one lock covers recovery and every mutation.
    """
    def __init__(self, state_dir, root_thread_id):
        if not root_thread_id or len(root_thread_id) > 200 or '\n' in root_thread_id:
            raise ValueError('invalid_root_thread_id')
        self.root = Path(state_dir)
        self.owner = root_thread_id
        self.path = self.root / 'reader.jsonl'
        self.lock = None
        self.effects = {}
        self.failed = False

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = (self.root / 'reader.lock').open('a')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._recover()
        except BaseException:
            self.lock.close()
            self.lock = None
            raise
        return self

    def __exit__(self, *args):
        self.lock.close()
        self.lock = None

    def _recover(self):
        self.effects = {}
        self.failed = False
        if not self.path.exists():
            append(self.path, {'type': 'binding', 'root_thread_id': self.owner})
            return
        lines = self.path.read_bytes().splitlines(keepends=True)
        for index, line in enumerate(lines):
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                if index == len(lines) - 1 and not line.endswith(b'\n'):
                    # A torn last claim never authorized an external action.
                    # Truncate it under this reader's lock before the next append.
                    with self.path.open('r+b') as stream:
                        stream.truncate(sum(map(len, lines[:index])))
                        stream.flush()
                        os.fsync(stream.fileno())
                    break
                raise ValueError('corrupt_reader_journal')
            if index == 0:
                if row != {'type': 'binding', 'root_thread_id': self.owner}:
                    raise ValueError('reader_root_binding_mismatch')
                continue
            if row.get('root_thread_id') != self.owner:
                raise ValueError('reader_record_root_mismatch')
            if row.get('type') == 'claimed':
                notification = validate(row['notification'])
                fx = notification['effect_id']
                if fx in self.effects:
                    raise ValueError('duplicate_journal_claim')
                self.effects[fx] = row
            elif row.get('type') == 'responded':
                claim = self.effects.get(row.get('effect_id'))
                if not claim or claim['type'] == 'responded':
                    raise ValueError('response_without_unique_claim')
                self.effects[row['effect_id']] = {**claim, **row}
            else:
                raise ValueError('invalid_reader_record')
        if not lines or not lines[0].endswith(b'\n'):
            # A binding itself was torn: nobody received a claim from this file.
            raise ValueError('incomplete_reader_binding')

    def _commit(self, row):
        if self.failed:
            raise RuntimeError('reader_commit_outcome_unknown_reopen_required')
        try:
            append(self.path, row)
        except BaseException:
            # A write/fsync failure may have left a complete record. Reopen and
            # recover before any retry; never append a second logical claim.
            self.failed = True
            raise

    def ingest(self, row, *, session_id, read_ref):
        if self.lock is None:
            raise RuntimeError('reader_lock_required')
        if self.failed:
            raise RuntimeError('reader_commit_outcome_unknown_reopen_required')
        if any(not isinstance(value, str) or not value.strip() or len(value) > 500
               for value in (session_id, read_ref)):
            raise ValueError('caller_session_and_terminal_read_reference_required')
        notification = validate(row)
        fx = notification['effect_id']
        previous = self.effects.get(fx)
        if previous:
            if previous['notification'] != notification:
                raise ValueError('effect_notification_conflict')
            return {'new': False, **previous}
        claim = {'type': 'claimed', 'root_thread_id': self.owner,
                 'notification': notification, 'session_id': session_id,
                 'terminal_read_ref': read_ref, 'received_at': stamp()}
        self._commit(claim)
        self.effects[fx] = claim
        return {'new': True, **claim}

    def responded(self, effect_id, response_ref):
        if self.lock is None:
            raise RuntimeError('reader_lock_required')
        if self.failed:
            raise RuntimeError('reader_commit_outcome_unknown_reopen_required')
        if not isinstance(response_ref, str) or not response_ref.strip() or len(response_ref) > 500:
            raise ValueError('real_response_reference_required')
        claim = self.effects.get(effect_id)
        if not claim:
            raise ValueError('unknown_reader_effect')
        if claim['type'] == 'responded':
            if claim['response_ref'] != response_ref:
                raise ValueError('response_reference_conflict')
            return claim
        receipt = {'type': 'responded', 'effect_id': effect_id, 'root_thread_id': self.owner,
                   'response_ref': response_ref, 'responded_at': stamp()}
        self._commit(receipt)
        self.effects[effect_id] = {**claim, **receipt}
        return self.effects[effect_id]


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', required=True)
    parser.add_argument('--root-thread-id', required=True)
    sub = parser.add_subparsers(dest='command', required=True)
    ingest = sub.add_parser('ingest', help='claim one minimal notification from a caller-owned capture')
    ingest.add_argument('--notification-file', required=True)
    ingest.add_argument('--session-id', required=True, help='session created by the root caller')
    ingest.add_argument('--read-ref', required=True, help='reference to the real terminal_read result')
    response = sub.add_parser('responded', help='record a real root response after the action')
    response.add_argument('--effect-id', required=True)
    response.add_argument('--response-ref', required=True)
    sub.add_parser('status', help='show claims and parent-response receipts without acting')
    args = parser.parse_args()
    with Reader(args.state_dir, args.root_thread_id) as reader:
        if args.command == 'ingest':
            path = Path(args.notification_file)
            if path.stat().st_size > 4096:
                raise ValueError('notification_size_cap')
            result = reader.ingest(json.loads(path.read_text()), session_id=args.session_id, read_ref=args.read_ref)
        elif args.command == 'responded':
            result = reader.responded(args.effect_id, args.response_ref)
        else:
            result = reader.effects
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
