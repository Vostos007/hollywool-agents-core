"""One exact, verified local Orca Chat route per decision-board notification."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools/hw-board'))
import hw_board
from hw_run_adoption import SESSION_ID, identities, orca_cli_command, profile_path

SUBJECT = 'Decision board answer saved'
SENDER = 'decision-board'
RECEIPT_ID = re.compile(r'[!-~]{1,256}')


def binding(claim, task, workspace):
    profile = profile_path()
    if profile is None or not workspace or len(workspace) > 1024:
        raise ValueError('an exact local Orca profile and workspace are required')
    return {'claim': hw_board.entity(claim), 'task': hw_board.identifier(task),
            'workspace': hw_board.field(workspace), 'profile': str(profile),
            'board_db': str(hw_board.db_path().absolute())}


def current_route(c, config):
    if c is None:
        return None
    claims = c.execute('''SELECT entries.* FROM claims JOIN entries ON entries.id=claims.owner
                         WHERE claims.entity=?''', (config['claim'],)).fetchone()
    if (claims is None or claims['id'] != claims['owner'] or claims['status'] != 'running'
            or not 0 <= time.time() - claims['heartbeat'] <= hw_board.LEASE_SECONDS):
        return None
    rows = c.execute('''SELECT id,orca_id,worktree,owner,message_id,target FROM chat_adoptions
                        WHERE profile=? AND task=? AND worktree=? AND owner=?
                          AND board_id IS NOT NULL AND orca_id IS NOT NULL''',
                     (config['profile'], config['task'], config['workspace'], claims['owner'])).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    if (not SESSION_ID.fullmatch(row['orca_id']) or not RECEIPT_ID.fullmatch(row['message_id'] or '')
            or row['target'] + '-session' != claims['kind']):
        return None
    proven = list(identities(Path(config['profile']), row['orca_id'], for_delivery=True))
    if len(proven) != 1 or proven[0][:3] != (row['orca_id'], row['worktree'], row['owner']):
        return None
    return ('orca_session_id:' + row['orca_id'], row['owner'], row['id'])


def sender():
    if sid := os.environ.get('ORCA_AGENT_SESSION_ID'):
        return 'orca_session_id:' + sid if SESSION_ID.fullmatch(sid) else None
    if handle := os.environ.get('ORCA_TERMINAL_HANDLE'):
        return handle if re.fullmatch(r'term_[A-Za-z0-9._-]{1,128}', handle) else None
    return SENDER


def call(command, *args):
    # No shell, no remote selector, no alternate executable, and no raw tool output in logs.
    try:
        proc = subprocess.run([command, 'orchestration', *args, '--environment', 'local', '--json', '--full'],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=3, check=False)
        if proc.returncode != 0 or len(proc.stdout) > 65536:
            return {}
        reply = json.loads(proc.stdout)
        if isinstance(reply, dict) and reply.get('ok') is True and isinstance(reply.get('result'), dict):
            return reply['result']
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        pass
    return {}


def message_id(result, row, body):
    message = result.get('message')
    if not isinstance(message, dict):
        return None
    mid = message.get('id')
    if (isinstance(mid, str) and RECEIPT_ID.fullmatch(mid)
            and message.get('to_handle') == row['recipient'] and message.get('type') == 'status'
            and message.get('thread_id') == row['request']
            and message.get('subject') == SUBJECT and message.get('body') == body):
        return mid
    return None


def deliver(store, answer):
    row = store.answer(answer)
    if row['message_id']:
        return row
    board = store.board()
    config = json.loads(board['binding'])
    if config != binding(config['claim'], config['task'], config['workspace']):
        return row  # Never read from, or send via, a different profile or ownership database.
    command = orca_cli_command()
    request = row['request']
    body = f'Decision board {board["id"]}; saved answer {answer}. Read the private local board state.'
    if row['recipient']:
        # A Chat send may already have landed. Do not retry the mutation, even if the answer
        # now belongs to another Shell or Orca says it has no receipt under this caller.
        lookup = call(command, 'request-show', '--request', request)
        if (lookup.get('state'), lookup.get('method'), lookup.get('requestId')) != (
                'completed', 'orchestration.send', request):
            return row
        result = lookup.get('receipt')
        if not isinstance(result, dict):
            return row
    else:
        actor = sender()
        if actor is None:
            return row
        try:
            # Fence a claim transfer until the (bounded) first send returns. Do not hold
            # the answer transaction over a subprocess: attempted state must survive a crash.
            with hw_board.connect(reserve_owner=True) as c:
                route = current_route(c, config)
                if route is None:
                    return row
                with store.connect(write=True) as state:
                    updated = state.execute('''UPDATE answers SET recipient=?,owner=?,adoption=?
                                               WHERE id=? AND recipient IS NULL''', (*route, answer)).rowcount
                row = store.answer(answer)
                if not updated:
                    return row
                # The attempt is now irrevocably bound to its request and original route.
                result = call(command, 'send', '--to', route[0], '--from', actor, '--type', 'status',
                              '--subject', SUBJECT, '--body', body, '--thread-id', request,
                              '--retry-request', request)
        except (OSError, ValueError, sqlite3.Error):
            return store.answer(answer)
    if mid := message_id(result, row, body):
        with store.connect(write=True) as state:
            # A late receipt can only complete its own frozen attempt, never another answer.
            state.execute('''UPDATE OR IGNORE answers SET message_id=? WHERE id=? AND request=?
                             AND recipient=? AND message_id IS NULL''', (mid, answer, request, row['recipient']))
    return store.answer(answer)
