"""Ticket 09 public seams: built page, loopback HTTP, and isolated Orca CLI."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, RemoteDisconnected
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from test_decision_board import BUILD, ROOT, BOARD_SRC

RECEIVER = BUILD.with_name('receiver.py')
WORKSPACE = 'test-repo::test-worktree'
CLAIM = 'test:decision-lease'
TASK = 'test-decision-task'


class OwnerURL:
    def __init__(self, value, proc):
        self._url = urlsplit(value)
        self._proc = proc

    def stop(self):
        self._proc.kill()
        self._proc.wait(timeout=5)

    def __getattr__(self, name):
        return getattr(self._url, name)


@pytest.fixture
def local(tmp_path):
    os.chmod(tmp_path, 0o700)
    state = tmp_path / 'decisions'
    page = tmp_path / 'board.html'
    page.write_text(BOARD_SRC, encoding='utf-8')
    subprocess.run([sys.executable, '-B', str(BUILD), str(page)], check=True, timeout=5)
    profile = tmp_path / 'orca-profile'
    profile.mkdir(mode=0o700)
    env = {'PATH': os.environ['PATH'], 'LANG': 'C.UTF-8', 'HOME': str(tmp_path),
           'XDG_CONFIG_HOME': str(tmp_path / 'config'),
           'XDG_STATE_HOME': str(tmp_path / 'state'), 'HW_BOARD_DB': str(tmp_path / 'hw-board.db'),
           'HW_RUN_STATE_DIR': str(tmp_path / 'state/hw-run'), 'HW_RUN_JOBS': str(tmp_path / 'jobs'),
           'ORCA_USER_DATA_PATH': str(profile), 'ORCA_CLI_COMMAND': str(tmp_path / 'fake-orca'),
           'PYTHONDONTWRITEBYTECODE': '1'}

    def command(*args):
        return [sys.executable, '-B', str(RECEIVER), args[0], '--state', str(state), *args[1:]]

    def run(*args, check=True):
        return subprocess.run(command(*args), env=env, text=True, capture_output=True,
                              check=check, timeout=10)

    @contextlib.contextmanager
    def serve():
        link = state / 'owner.url'
        before = link.read_text() if link.exists() else None
        args = command('serve', '--html', str(page), '--claim', CLAIM, '--task', TASK,
                       '--workspace', WORKSPACE, '--port', '0')
        with subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as proc:
            try:
                for _ in range(150):
                    if proc.poll() is not None:
                        pytest.fail(f'receiver startup failed: {proc.communicate()}')
                    value = link.read_text() if link.exists() else None
                    if value and value != before:
                        break
                    time.sleep(0.02)
                else:
                    pytest.fail('receiver did not issue a private link')
                assert link.stat().st_mode & 0o777 == 0o600
                yield OwnerURL(value.strip(), proc)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=5)

    return state, page, env, run, serve


def http(url, method='GET', path='/board', body=None, headers=None):
    opts = {'Authorization': f'Bearer {url.fragment}', 'Origin': f'http://{url.netloc}'}
    if body is not None:
        opts['Content-Type'] = 'application/json'
        if isinstance(body, dict):
            body = json.dumps(body)
    opts.update(headers or {})
    conn = HTTPConnection(url.hostname, url.port, timeout=8)
    try:
        conn.request(method, path, body=body, headers=opts)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def envelope(url, **kwargs):
    status, page = http(url)
    assert status == 200
    match = re.search(rb'<meta name="hw:local-board" content="([\w-]+):([0-9a-f]{64})">', page)
    assert match
    board, revision = (part.decode() for part in match.groups())
    return {'board': board, 'revision': revision, 'id': str(uuid4()),
            'answers': {'q1': 'Да', 'c1': 'synthetic note'}, **kwargs}


def submit(url, data, **headers):
    return http(url, 'POST', '/answers', data, headers)


def test_local_http_requires_capability_origin_revision_and_bounded_body(local):
    state, _, _, _, serve = local
    with serve() as url:
        status, boot = http(url, path='/', headers={'Authorization': ''})
        assert status == 200 and BOARD_SRC.encode() not in boot
        assert http(url, headers={'Authorization': 'Bearer invalid'})[0] == 403
        data = envelope(url)
        assert submit(url, data, Origin='http://localhost')[0] == 403
        assert submit(url, data, Host='localhost')[0] == 403
        assert submit(url, data, Authorization='Bearer invalid')[0] == 403
        assert submit(url, data, **{'Content-Type': 'text/plain'})[0] == 415
        assert submit(url, {**data, 'answers': {'c1': 'a' * 65536}})[0] == 413
        assert submit(url, {**data, 'board': str(uuid4())})[0] == 409
        assert submit(url, {**data, 'revision': '0' * 64})[0] == 409
        assert submit(url, {**data, 'answers': {'q1': ['Да']}})[0] == 400
        assert submit(url, data)[0] == 202
        assert (state / 'decisions.db').stat().st_mode & 0o777 == 0o600


def test_receiver_refuses_a_tampered_built_page(local):
    state, page, _, run, _ = local
    page.write_text(page.read_text().replace('decision-board-send v2', 'modified'), encoding='utf-8')
    result = run('serve', '--html', str(page), '--claim', CLAIM, '--task', TASK,
                 '--workspace', WORKSPACE, check=False)
    assert result.returncode == 2 and not state.exists()


def test_saved_answer_restarts_and_survives_rebuild_without_reusing_identity(local):
    _, page, _, run, serve = local
    with serve() as old_url:
        data = envelope(old_url)
        assert submit(old_url, data)[0] == 202
        assert submit(old_url, data)[0] == 202
        assert submit(old_url, {**data, 'answers': {'q1': 'Нет'}})[0] == 409
        page.write_text(BOARD_SRC.replace('Тестовый вопрос', 'Новый вопрос'), encoding='utf-8')
        subprocess.run([sys.executable, '-B', str(BUILD), str(page)], check=True, timeout=5)
        with serve() as url:
            new = envelope(url)
            assert new['board'] == data['board'] and new['revision'] != data['revision']
            assert submit(url, data)[0] == 409
            assert submit(old_url, data)[0] == 409
            assert submit(url, new)[0] == 202
    saved = json.loads(run('read', data['id']).stdout)
    assert saved['answers'] == data['answers'] and saved['state'] == 'pending'
    assert saved['revision'] == data['revision']


FAKE_ORCA = '''#!/usr/bin/env python3
import json, os, signal, sys
from pathlib import Path
from uuid import UUID

assert os.environ['WAVE_D_ORCA_AUTHORITY'] == 'local-fixture'
root = Path.home()
args = sys.argv[1:]

def arg(flag):
    return args[args.index(flag) + 1]

def out(result):
    print(json.dumps({'ok': True, 'result': result}))

if args == ['agent', 'list', '--json']:
    previous = root / 'target'
    agents = [{'orcaSessionId': previous.read_text().removeprefix('orca_session_id:')}] if previous.exists() else []
    out({'agents': agents, 'truncated': False})
    sys.exit()

if args[:2] == ['agent', 'launch']:
    assert arg('--surface') == 'chat'
    assert arg('--agent') in ('claude', 'antigravity', 'codex')
    out(json.loads((root / 'launch.json').read_text()))
    sys.exit()

assert args[-4:] == ['--environment', 'local', '--json', '--full']
mail = root / 'mail.jsonl'
rows = [json.loads(line) for line in mail.read_text().splitlines()] if mail.exists() else []
mode = (root / 'orca-mode').read_text() if (root / 'orca-mode').exists() else ''
if args[:2] == ['orchestration', 'send']:
    request = arg('--retry-request')
    assert str(UUID(request, version=4)) == request == arg('--thread-id')
    expected = (root / 'target').read_text()
    assert arg('--to') == expected and expected.startswith('orca_session_id:')
    sid = os.environ.get('ORCA_AGENT_SESSION_ID')
    assert arg('--type') == 'status' and arg('--from') == ('orca_session_id:' + sid if sid else 'decision-board')
    body = arg('--body')
    assert len(body.encode()) < 256 and 'synthetic note' not in body and '#' not in body
    assert request not in {row['thread_id'] for row in rows}
    msg = {'id': f'message-{len(rows)+1}', 'to_handle': expected, 'subject': arg('--subject'),
           'body': body, 'thread_id': request, 'type': 'status'}
    if mode == 'refusal':
        sys.exit(3)
    with mail.open('a') as f:
        f.write(json.dumps(msg) + '\\n')
        f.flush()
        os.fsync(f.fileno())
    if mode == 'crash':
        os.kill(os.getppid(), signal.SIGKILL)  # Only the receiver subprocess under this fixture.
    else:
        out({'message': msg})
    sys.exit()
if args[:2] == ['orchestration', 'request-show']:
    request = arg('--request')
    matches = [r for r in rows if r['thread_id'] == request]
    if mode in ('absent', 'pending') or not matches:
        out({'state': 'pending' if mode == 'pending' else 'absent', 'requestId': request})
    else:
        msg = rows[0] if mode == 'stale' else matches[0]
        if mode == 'foreign':
            msg = {**msg, 'to_handle': 'orca_session_id:other-fixture'}
        out({'state': 'completed', 'method': 'orchestration.send', 'requestId': request,
             'receipt': {'message': msg}})
    sys.exit()
raise SystemExit(99)
'''


@pytest.fixture
def orca(local, tmp_path):
    _, _, env, _, _ = local
    adapter = tmp_path / 'fake-orca'
    adapter.write_text(FAKE_ORCA, encoding='utf-8')
    adapter.chmod(0o700)
    env['WAVE_D_ORCA_AUTHORITY'] = 'local-fixture'
    profile = tmp_path / 'orca-profile'
    db = profile / 'agent-session-domain.db'
    with sqlite3.connect(db) as c:
        c.execute('CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT)')
    job = tmp_path / 'jobs/local-job'
    job.mkdir(parents=True, mode=0o700)
    owner, entry = 'codex:initial', 'initial-entry'
    (job / 'request.json').write_text(json.dumps({'task_id': TASK, 'owner': owner}))
    (job / 'status.json').write_text(json.dumps({'state': 'running', 'runner_pid': os.getpid(),
                                                'owner': owner, 'task_id': TASK}))
    subprocess.run([str(ROOT / 'bin/hw-board'), 'register', '--kind', 'codex-session',
                    '--id', entry, '--owner', owner, '--task', TASK, '--claim', CLAIM],
                   env=env, capture_output=True, check=True, timeout=5)
    subprocess.run([str(ROOT / 'bin/hw-board'), 'claim', CLAIM, '--owner', entry],
                   env=env, capture_output=True, check=True, timeout=5)

    def handoff(shell, *, workspace=WORKSPACE):
        nonlocal owner, entry
        sid, provider = str(uuid4()), 'native-' + shell
        agent = 'antigravity' if shell == 'agy' else shell
        transport = {'codex': 'codex-app-server', 'claude': 'claude-sdk', 'agy': 'acp'}[shell]
        record = {
            'schemaVersion': 2, 'sessionId': sid, 'provider': agent,
            'location': {'workspaceId': workspace, 'executionHostId': 'local'},
            'providerHandleChain': [{'linkId': 'link', 'mintedAtFence': 1,
                                     'handle': {'agent': agent, 'transport': transport, 'nativeId': provider}}],
            'lease': {'sessionId': sid, 'claimStatus': 'live', 'runtimeKind': 'native',
                      'runtimeFence': 1, 'provenHandleLinkId': 'link'},
        }
        with sqlite3.connect(db) as c:
            c.execute('INSERT INTO agent_session_records VALUES (?,?)', (sid, json.dumps(record)))
        launch = {'worktreeId': workspace, 'outcome': {'kind': 'structured', 'sessionId': sid},
                  'prompt': {'delivery': 'submit', 'outcome': 'journaled', 'messageId': 'launch-' + shell}}
        (tmp_path / 'launch.json').write_text(json.dumps(launch))
        proc = subprocess.run([str(ROOT / 'bin/horcachat'), shell, '--task-id', TASK, '--board-id', entry,
                               '--from-owner', owner, '--json'], env=env, capture_output=True, timeout=10)
        assert proc.returncode == 0
        owner = entry = f'{shell}:{provider}'
        (tmp_path / 'target').write_text('orca_session_id:' + sid)
        return sid, owner

    def mail():
        path = tmp_path / 'mail.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    return handoff, mail, db, tmp_path / 'orca-mode'


def test_consecutive_horcachat_transfers_route_to_exact_current_chat(local, orca):
    _, _, env, run, serve = local
    handoff, mail, _, _ = orca
    env['ORCA_AGENT_SESSION_ID'] = str(uuid4())  # The receiver does not impersonate a service inside a Chat.
    with serve() as url:
        for n, shell in enumerate(('claude', 'agy', 'codex'), start=1):
            sid, owner = handoff(shell)
            data = envelope(url)
            assert submit(url, data)[0] == 200
            assert submit(url, data)[0] == 200
            saved = json.loads(run('read', data['id']).stdout)
            rows = mail()
            assert len(rows) == n
            receipt = rows[-1]
            assert saved['answers'] == data['answers'] and saved['owner'] == owner
            assert saved['state'] == 'stored' and saved['message_id'] == receipt['id']
            assert receipt['to_handle'] == saved['recipient'] == 'orca_session_id:' + sid
            assert saved['request'] == receipt['thread_id'] and data['id'] in receipt['body']


def test_killed_after_commit_restarts_and_sends_to_reverified_owner(local, orca):
    _, _, env, run, serve = local
    handoff, mail, _, _ = orca
    old, _ = handoff('claude')
    with serve() as url, sqlite3.connect(env['HW_BOARD_DB']) as lock, ThreadPoolExecutor(1) as pool:
        data = envelope(url)
        lock.execute('BEGIN IMMEDIATE')
        client = pool.submit(submit, url, data)
        for _ in range(35):
            if json.loads(run('list').stdout) == [{'id': data['id'], 'state': 'pending'}]:
                break
        else:
            pytest.fail('answer did not become durable before owner resolution')
        url.stop()
        with pytest.raises(RemoteDisconnected):
            client.result(timeout=5)
        assert not mail()
    new, _ = handoff('agy')
    assert old != new
    with serve() as url:
        assert submit(url, data)[0] == 200
    saved = json.loads(run('read', data['id']).stdout)
    assert saved['answers'] == data['answers'] and saved['recipient'] == 'orca_session_id:' + new
    assert len(mail()) == 1


def test_lost_receipt_is_reconciled_without_resend_or_rebinding(local, orca):
    _, _, _, run, serve = local
    handoff, mail, _, mode = orca
    old, _ = handoff('claude')
    with serve() as url:
        first = envelope(url)
        assert submit(url, first)[0] == 200
        lost = envelope(url)
        mode.write_text('crash')
        with pytest.raises(RemoteDisconnected):
            submit(url, lost)
        assert len(mail()) == 2
        assert json.loads(run('list').stdout)[-1] == {'id': lost['id'], 'state': 'uncertain'}
    new, _ = handoff('agy')
    for value in ('absent', 'pending', 'stale', 'foreign'):
        mode.write_text(value)
        assert json.loads(run('retry', lost['id']).stdout)['state'] == 'uncertain'
        assert len(mail()) == 2
    mode.write_text('')
    assert json.loads(run('retry', lost['id']).stdout)['state'] == 'stored'
    saved = json.loads(run('read', lost['id']).stdout)
    assert saved['recipient'] == 'orca_session_id:' + old and saved['message_id'] == mail()[1]['id']
    with serve() as url:
        later = envelope(url)
        assert submit(url, later)[0] == 200
    assert len(mail()) == 3 and mail()[2]['to_handle'] == 'orca_session_id:' + new


def test_refuses_stale_or_wrong_workspace_and_preserves_known_refusal(local, orca):
    _, _, _, run, serve = local
    handoff, mail, db, mode = orca
    handoff('claude')
    handoff('agy', workspace='other-workspace')
    with serve() as url:
        data = envelope(url)
        assert submit(url, data)[0] == 202 and not mail()
        assert json.loads(run('read', data['id']).stdout)['state'] == 'pending'
        sid, _ = handoff('codex')
        with sqlite3.connect(db) as c:
            c.execute("UPDATE agent_session_records SET record_json=json_set(record_json, '$.lease.claimStatus', 'reserved') WHERE session_id=?", (sid,))
        assert submit(url, data)[0] == 202 and not mail()
        with sqlite3.connect(db) as c:
            c.execute("UPDATE agent_session_records SET record_json=json_set(record_json, '$.lease.claimStatus', 'live') WHERE session_id=?", (sid,))
        mode.write_text('refusal')
        assert submit(url, data)[0] == 202 and not mail()
        mode.write_text('')
        assert json.loads(run('retry', data['id']).stdout)['state'] == 'uncertain' and not mail()
    saved = json.loads(run('read', data['id']).stdout)
    assert saved['answers'] == data['answers'] and saved['recipient'] == 'orca_session_id:' + sid
