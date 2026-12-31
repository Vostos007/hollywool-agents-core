"""Public CLI checks for cross-shell handoff."""
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_run_handoff_transfers_live_job(tmp_path):
    jobs = tmp_path / 'jobs'
    job = jobs / 'job-one'
    job.mkdir(parents=True, mode=0o700)
    jobs.chmod(0o700)
    request = {'task_id': 'demo', 'owner': 'claude:old', 'workdir': str(tmp_path), 'task_mode': 'review'}
    status = {'state': 'running', 'runner_pid': os.getpid(), 'owner': 'claude:old'}
    for name, data in [('request.json', request), ('status.json', status)]:
        (job / name).write_text(json.dumps(data))
    env = {**os.environ, 'HW_RUN_JOBS': str(jobs), 'HOME': str(tmp_path),
           'XDG_STATE_HOME': str(tmp_path / 'state')}
    result = subprocess.run([str(ROOT / 'bin/hw-run'), 'handoff', '--task-id', 'demo',
                             '--from', 'claude:old', '--to', 'orca:new'],
                            env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    for name in ('request.json', 'status.json'):
        assert json.loads((job / name).read_text())['owner'] == 'orca:new'
    assert json.loads((tmp_path / 'handoffs.jsonl').read_text())['job_ids'] == ['job-one']
    (job / 'status.json').write_text(json.dumps(status))  # stale runner update
    (job / 'request.json').write_text(json.dumps(request))  # stale request cannot override owner.json
    sys.path.insert(0, str(ROOT / 'tools/hw-run'))
    try:
        import hw_run
        previous = os.environ.get('HW_RUN_JOBS')
        os.environ['HW_RUN_JOBS'] = str(jobs)
        try:
            assert hw_run._busy_task_or_folder(task_id='demo', owner='orca:new',
                                              task_mode='review', workdir=tmp_path) is None
            assert hw_run._busy_task_or_folder(task_id='demo', owner='claude:old',
                                              task_mode='review', workdir=tmp_path)['owner'] == 'orca:new'
            assert hw_run.list_jobs()[0]['owner'] == 'orca:new'
        finally:
            if previous is None:
                del os.environ['HW_RUN_JOBS']
            else:
                os.environ['HW_RUN_JOBS'] = previous
    finally:
        sys.path.pop(0)
    again = subprocess.run([str(ROOT / 'bin/hw-run'), 'handoff', '--task-id', 'demo',
                            '--from', 'orca:new', '--to', 'codex:next'],
                           env=env, text=True, capture_output=True, check=False)
    assert again.returncode == 0, again.stdout + again.stderr


def test_run_handoff_refusal_ambient_owner_rollback_and_redaction(tmp_path):
    jobs = tmp_path / 'jobs'
    job = jobs / 'job-one'
    job.mkdir(parents=True, mode=0o700)
    jobs.chmod(0o700)
    request = {'task_id': 'demo', 'owner': 'claude:old', 'workdir': str(tmp_path), 'task_mode': 'review'}
    status = {'state': 'running', 'runner_pid': os.getpid(), 'owner': 'claude:old'}
    for name, data in [('request.json', request), ('status.json', status)]:
        (job / name).write_text(json.dumps(data))
    env = {**os.environ, 'HW_RUN_JOBS': str(jobs), 'HOME': str(tmp_path),
           'XDG_STATE_HOME': str(tmp_path / 'state'), 'HW_RUN_OWNER': 'codex:other'}

    def handoff(*args):
        return subprocess.run([str(ROOT / 'bin/hw-run'), 'handoff', '--task-id', 'demo',
                               '--to', 'orca:new', *args], env=env, text=True, capture_output=True)

    before = [(job / name).read_bytes() for name in ('request.json', 'status.json')]
    for args in ((), ('--from', 'codex:other')):
        result = handoff(*args)
        assert result.returncode == 2, result.stdout + result.stderr
        assert json.loads(result.stdout)['owner'] == 'claude:old'
        assert [(job / name).read_bytes() for name in ('request.json', 'status.json')] == before
    env['HW_RUN_OWNER'] = 'claude:old'
    secret = ''.join(map(chr, (103, 104, 112, 95))) + 'abcdefghijklmnopqrstuvwxyz1234567890'
    result = handoff('--note', 'token ' + secret + ' ' + 'long note ' * 60)
    assert result.returncode == 0, result.stdout + result.stderr
    journal = tmp_path / 'handoffs.jsonl'
    assert secret not in journal.read_text()
    assert len(json.loads(journal.read_text())['note']) == 512
    assert journal.stat().st_mode & 0o777 == 0o600
    rollback = subprocess.run([str(ROOT / 'bin/hw-run'), 'handoff', '--task-id', 'demo',
                               '--from', 'orca:new', '--to', 'claude:old', '--reason', 'rollback'],
                              env=env, text=True, capture_output=True)
    assert rollback.returncode == 0, rollback.stdout + rollback.stderr
    for name in ('request.json', 'status.json'):
        assert json.loads((job / name).read_text())['owner'] == 'claude:old'
    (job / 'status.json').write_text(json.dumps({'state': 'done', 'owner': 'claude:old'}))
    assert handoff('--from', 'codex:other').returncode == 0
    assert json.loads(journal.read_text().splitlines()[-1])['job_ids'] == []


@pytest.fixture
def handoff_jobs(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'tools/hw-run'))
    import hw_run

    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('HW_RUN_OWNER', 'claude:old')
    jobs = tmp_path / 'jobs'
    monkeypatch.setenv('HW_RUN_JOBS', str(jobs))
    jobs.mkdir(mode=0o700)
    before = {}
    for name in ('job-one', 'job-two'):
        job = jobs / name
        job.mkdir(mode=0o700)
        owner = 'codex:stale' if name == 'job-one' else 'claude:old'
        fixtures = {
            'request.json': {'task_id': 'demo', 'owner': owner, 'workdir': str(tmp_path)},
            'status.json': {'task_id': 'demo', 'state': 'running', 'runner_pid': os.getpid(),
                            'owner': owner, 'progress': name},
        }
        if name == 'job-one':
            fixtures['owner.json'] = {'owner': 'claude:old', 'handed_off_from': 'codex:stale',
                                      'handed_off_at': '2026-11-30T00:00:00Z'}
        for file, data in fixtures.items():
            (job / file).write_text(json.dumps(data))
        for file in ('request.json', 'status.json', 'owner.json'):
            path = job / file
            before[path] = path.read_bytes() if path.exists() else None
    return hw_run, jobs, before


def assert_failed_handoff_restored(hw_run, before, capsys):
    assert {path: path.read_bytes() if path.exists() else None for path in before} == before
    assert hw_run.main(['list', '--task', 'demo']) == 0
    listed = json.loads(capsys.readouterr().out)['jobs']
    assert [(job['job_id'], job['owner'], job['mine']) for job in listed] == [
        ('job-one', 'claude:old', True), ('job-two', 'claude:old', True)]


def test_run_handoff_restores_both_jobs_on_second_job_write_failure(handoff_jobs, monkeypatch, capsys):
    hw_run, jobs, before = handoff_jobs
    status_path = jobs / 'job-two/status.json'
    replace = Path.replace
    first_job_locked = False

    def fail_second_status(source, target):
        nonlocal first_job_locked
        if target == status_path:
            # A concurrent status writer for the first job must wait until rollback is complete.
            with (jobs / 'job-one/.lock').open('rb') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    first_job_locked = True
            raise OSError(errno.ENOSPC, 'injected status write failure')
        return replace(source, target)

    monkeypatch.setattr(Path, 'replace', fail_second_status)
    assert hw_run.main(['handoff', '--task-id', 'demo', '--to', 'orca:new']) == 1
    assert json.loads(capsys.readouterr().out)['reason'] == 'launch_error'
    assert_failed_handoff_restored(hw_run, before, capsys)
    assert first_job_locked
    assert not (jobs.parent / 'handoffs.jsonl').exists()
    assert not list(jobs.glob('job-*/*.tmp')) and not list(jobs.glob('job-*/.handoff-*'))


@pytest.mark.parametrize('raises', [True, False], ids=['io-error', 'short-write'])
def test_run_handoff_restores_jobs_and_journal_after_partial_append(handoff_jobs, monkeypatch, capsys, raises):
    hw_run, jobs, before = handoff_jobs
    journal = jobs.parent / 'handoffs.jsonl'
    prior = b'{"task_id":"previous"}\n'
    journal.write_bytes(prior)
    private_file = hw_run.private_file

    def fail_journal_append(path, **kwargs):
        handle = private_file(path, **kwargs)
        if path != journal:
            return handle

        write = handle.write

        def short_write(data):
            size = write(data[:12])
            if raises:
                raise OSError(errno.ENOSPC, 'injected journal write failure')
            return size

        handle.write = short_write
        return handle

    args = ['handoff', '--task-id', 'demo', '--to', 'orca:new']
    with monkeypatch.context() as patch:
        patch.setattr(hw_run, 'private_file', fail_journal_append)
        assert hw_run.main(args) == 1
    assert json.loads(capsys.readouterr().out)['reason'] == 'launch_error'
    assert_failed_handoff_restored(hw_run, before, capsys)
    assert journal.read_bytes() == prior
    assert hw_run.main(args) == 0
    assert json.loads(capsys.readouterr().out)['job_ids'] == ['job-one', 'job-two']
    assert [json.loads(line)['task_id'] for line in journal.read_bytes().splitlines()] == ['previous', 'demo']


@pytest.mark.parametrize('window', ['backup-link', 'rollback', 'after-fsync'])
def test_run_handoff_sigint_keeps_receipt_journal_and_owners_coherent(handoff_jobs, monkeypatch, capsys, window):
    hw_run, jobs, before = handoff_jobs
    journal = jobs.parent / 'handoffs.jsonl'
    prior = b'{"task_id":"previous"}\n'
    journal.write_bytes(prior)
    link, replace, path_replace, fsync = os.link, os.replace, Path.replace, os.fsync
    signals = []

    def interrupt():
        signals.append(True)
        os.kill(os.getpid(), signal.SIGINT)

    def link_backup(*args, **kwargs):
        link(*args, **kwargs)
        if not signals:
            interrupt()

    def write_status(source, target):
        result = path_replace(source, target)
        if target == jobs / 'job-two/status.json':
            interrupt()
        return result

    def restore_backup(source, target):
        replace(source, target)
        if len(signals) == 1 and Path(source).name.startswith('.handoff-'):
            interrupt()

    def sync_journal(fd):
        fsync(fd)
        interrupt()

    if window == 'backup-link':
        monkeypatch.setattr(os, 'link', link_backup)
    elif window == 'rollback':
        monkeypatch.setattr(Path, 'replace', write_status)
        monkeypatch.setattr(os, 'replace', restore_backup)
    else:
        monkeypatch.setattr(os, 'fsync', sync_journal)

    try:
        code = hw_run.main(['handoff', '--task-id', 'demo', '--to', 'orca:new', '--json'])
    except KeyboardInterrupt:
        code = 130
    stdout = capsys.readouterr().out
    assert len(signals) == (2 if window == 'rollback' else 1)
    assert not list(jobs.glob('job-*/.handoff-*'))
    if window == 'after-fsync':
        assert code == 0, stdout
        assert json.loads(stdout)['ok'] is True
        assert [json.loads(line)['task_id'] for line in journal.read_bytes().splitlines()] == ['previous', 'demo']
        assert {json.loads(path.read_bytes())['owner'] for path in before} == {'orca:new'}
    else:
        assert code != 0 and 'прервана' in json.loads(stdout)['reason']
        assert journal.read_bytes() == prior
        assert_failed_handoff_restored(hw_run, before, capsys)


def test_run_handoff_keeps_preimage_when_restore_fails(handoff_jobs, monkeypatch, capsys):
    hw_run, jobs, before = handoff_jobs
    target = jobs / 'job-one/request.json'
    replace = os.replace
    journal = jobs.parent / 'handoffs.jsonl'
    journal.write_bytes(b'{"task_id":"previous"}\n')

    def fail_restore(source, dest):
        if dest == target and Path(source).name.startswith('.handoff-'):
            raise OSError(errno.ENOSPC, 'injected restore failure')
        replace(source, dest)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', fail_restore)
        patch.setattr(os, 'fsync', lambda _: pytest.fail('unexpected commit'))
        # Fail after the files change, but before the journal append.
        original_replace = Path.replace

        def fail_last_write(path, dest):
            if dest == jobs / 'job-two/status.json':
                raise OSError(errno.ENOSPC, 'injected status write failure')
            return original_replace(path, dest)

        patch.setattr(Path, 'replace', fail_last_write)
        assert hw_run.main(['handoff', '--task-id', 'demo', '--to', 'orca:new']) != 0
    assert 'неполный откат' in json.loads(capsys.readouterr().out)['reason']
    (preimage,) = target.parent.glob('.handoff-*-request.json')
    assert preimage.read_bytes() == before[target]
    replace(preimage, target)
    assert_failed_handoff_restored(hw_run, before, capsys)
    assert journal.read_bytes() == b'{"task_id":"previous"}\n'


@pytest.mark.parametrize('contended', ['tasks', 'job', 'retry'])
def test_run_handoff_refuses_contested_lock_before_writing(handoff_jobs, monkeypatch, capsys, tmp_path, contended):
    hw_run, jobs, before = handoff_jobs
    monkeypatch.setattr(hw_run, 'HANDOFF_LOCK_WAIT_S', 0.10, raising=False)
    lock = tmp_path / 'state/hw-run/tasks.lock' if contended == 'tasks' else jobs / 'job-two/.lock'
    lock.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    status = jobs / 'job-two/status.json'
    moved = status.with_suffix('.moved')
    with lock.open('w') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        if contended == 'retry':
            status.replace(moved)

        def release_lock():
            if moved.exists():
                moved.replace(status)
            fcntl.flock(handle, fcntl.LOCK_UN)

        # Release even on old unbounded code, then require a refusal rather than a late commit.
        release = threading.Timer(0.65, release_lock)
        release.start()
        try:
            code = hw_run.main(['handoff', '--task-id', 'demo', '--to', 'orca:new', '--json'])
        finally:
            release.cancel()
            release.join()
            release_lock()
    assert code == 2
    assert 'замок' in json.loads(capsys.readouterr().out)['reason']
    assert_failed_handoff_restored(hw_run, before, capsys)
    assert not (jobs.parent / 'handoffs.jsonl').exists()
    assert not list(jobs.glob('job-*/.handoff-*'))


def test_run_handoff_reads_note_without_holding_tasks_lock(handoff_jobs, monkeypatch, capsys, tmp_path):
    hw_run, _, _ = handoff_jobs
    note = tmp_path / 'handoff.md'
    note.write_bytes(b'document')
    path_open = Path.open

    def check_note_read(path, *args, **kwargs):
        if path == note:
            with hw_run.tasks_lock(wait_s=0):
                pass
        return path_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', check_note_read)
    assert hw_run.main(['handoff', '--task-id', 'demo', '--to', 'orca:new', '--note', str(note)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert json.loads(Path(receipt['journal']).read_text())['note_sha256'] == hashlib.sha256(b'document').hexdigest()


@pytest.mark.parametrize('content', [b'\xff\xfe\x00binary', b'private document' * 140000], ids=['binary', 'large'])
def test_run_handoff_records_only_redacted_file_metadata(relay, tmp_path, content):
    root = tmp_path / 'jobs'
    secret = ''.join(map(chr, (103, 104, 112, 95))) + 'abcdefghijklmnopqrstuvwxyz1234567890'
    doc = tmp_path / (secret + '.bin')
    doc.write_bytes(content)
    result = subprocess.run([str(ROOT / 'bin/hw-run'), 'handoff', '--task-id', 'demo',
                             '--to', 'orca:new', '--note', str(doc)], text=True, capture_output=True,
                            env={**os.environ, 'HW_RUN_JOBS': str(root)})
    assert result.returncode == 0, result.stdout + result.stderr
    journal = tmp_path / 'handoffs.jsonl'
    payload = journal.read_text()
    record = json.loads(payload)
    assert record['note_sha256'] == hashlib.sha256(content).hexdigest()
    assert record['note_path'].endswith('.bin') and secret not in payload
    assert 'note' not in record and len(payload) < 1024


def test_board_handoff_preserves_claims_and_refuses_foreign_owner(tmp_path):
    env = {**os.environ, 'HW_BOARD_DB': str(tmp_path / 'board.db')}

    def board(*args):
        return subprocess.run([str(ROOT / 'bin/hw-board'), *args], env=env,
                              text=True, capture_output=True, check=False)

    assert board('register', '--kind', 'claude-session', '--id', 'record',
                 '--owner', 'claude:old', '--claim', 'demo:branch').returncode == 0
    denied = board('handoff', '--id', 'record', '--from', 'codex:other', '--to', 'agy:new')
    assert denied.returncode == 2
    result = board('handoff', '--id', 'record', '--from', 'claude:old', '--to', 'agy:new',
                   '--to-kind', 'agy-session')
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert isinstance(receipt.pop('previous_heartbeat'), float)
    assert receipt == {
        'id': 'record', 'from_owner': 'claude:old', 'previous_kind': 'claude-session',
        'to_owner': 'agy:new', 'kind': 'agy-session', 'previous_status': 'running',
    }
    listing = board('ls')
    assert 'demo:branch' in listing.stdout and 'agy:new' in listing.stdout
    rollback = board('handoff', '--id', 'record', '--from', 'agy:new', '--to', 'claude:old',
                     '--to-kind', 'claude-session')
    assert rollback.returncode == 0


def test_board_handoff_sigint_after_commit_keeps_receipt(owned_task, tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(ROOT / 'tools/hw-board'))
    import hw_board

    connect = sqlite3.connect

    class InterruptAtCommit(sqlite3.Connection):
        def commit(self):
            super().commit()
            os.kill(os.getpid(), signal.SIGINT)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, 'connect', lambda *args, **kw: connect(*args, factory=InterruptAtCommit, **kw))
        try:
            code = hw_board.main(['handoff', '--id', 'record', '--from', 'claude:old', '--to', 'agy:new'])
        except KeyboardInterrupt:
            code = 130
    stdout = capsys.readouterr().out
    assert code == 0, stdout
    assert json.loads(stdout)['from_owner'] == 'claude:old'
    with sqlite3.connect(tmp_path / 'board.db') as conn:
        assert conn.execute('SELECT owner FROM entries').fetchall() == [('agy:new',)]


def test_board_handoff_expired_or_closed_record(tmp_path):
    db = tmp_path / 'board.db'
    env = {**os.environ, 'HW_BOARD_DB': str(db)}

    def board(*args):
        return subprocess.run([str(ROOT / 'bin/hw-board'), *args], env=env,
                              text=True, capture_output=True, check=False)

    for record in ('expired', 'closed'):
        assert board('register', '--kind', 'claude-session', '--id', record,
                     '--owner', 'claude:old').returncode == 0
    with sqlite3.connect(db) as conn:
        conn.execute('UPDATE entries SET heartbeat=? WHERE id=?', (time.time() - 1801, 'expired'))
    assert board('close', 'closed', '--owner', 'claude:old').returncode == 0
    for record, status in (('expired', 'running'), ('closed', 'closed')):
        with sqlite3.connect(db) as conn:
            heartbeat, = conn.execute('SELECT heartbeat FROM entries WHERE id=?', (record,)).fetchone()
        result = board('handoff', '--id', record, '--from', 'codex:other', '--to', 'agy:new',
                       '--to-kind', 'agy-session')
        assert result.returncode == 0, result.stderr
        receipt = json.loads(result.stdout)
        assert receipt['from_owner'] == 'claude:old'
        assert (receipt['previous_status'], receipt['previous_heartbeat']) == (status, heartbeat)
        rollback = board('handoff', '--id', record, '--from', 'agy:new', '--to', receipt['from_owner'],
                         '--to-kind', receipt['previous_kind'], '--restore-status', receipt['previous_status'],
                         '--restore-heartbeat', str(receipt['previous_heartbeat']))
        assert rollback.returncode == 0, rollback.stderr
        refused = board('handoff', '--id', record, '--from', 'agy:new', '--to', 'codex:other',
                        '--restore-status', status, '--restore-heartbeat', str(heartbeat))
        assert refused.returncode == 2
        with sqlite3.connect(db) as conn:
            assert conn.execute('SELECT owner, kind, status, heartbeat FROM entries WHERE id=?',
                                (record,)).fetchone() == ('claude:old', 'claude-session', status, heartbeat)


@pytest.fixture
def relay(tmp_path, monkeypatch):
    for key in ('HW_RUN_JOBS', 'HW_RUN_OWNER', 'CLAUDE_CODE_SESSION_ID', 'ANTIGRAVITY_CONVERSATION_ID',
                'CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'ORCA_AGENT_SESSION_ID', 'HW_MODELS_DISCOVERED',
                'HORCACHAT_LAUNCH_TIMEOUT', 'ORCA_USER_DATA_PATH', 'ORCA_STRUCTURED_SESSION',
                'HW_RUN_JOB_ID', 'HW_RUN_CONFINEMENT'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('HW_RUN_STATE_DIR', str(tmp_path / 'state/hw-run'))
    monkeypatch.setenv('HW_BOARD_DB', str(tmp_path / 'board.db'))
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    orca = tmp_path / 'orca'
    monkeypatch.setenv('ORCA_CLI_COMMAND', str(orca))
    orca.write_text('''#!/usr/bin/env python3
import json, os, signal, sys, time
from pathlib import Path
if sys.argv[1:3] == ['agent', 'show']:
    Path.home().joinpath('orca-show-argv.json').write_text(json.dumps(sys.argv[1:]))
    if os.environ.get('FAKE_ORCA_SHOW_INTERRUPT'):
        os.kill(os.getppid(), signal.SIGINT)
    print(os.environ.get('FAKE_ORCA_SHOW_REPLY', '{"ok": true, "result": {"places": []}}'), flush=True)
    sys.exit(int(os.environ.get('FAKE_ORCA_SHOW_EXIT', '0')))
if sys.argv[1:3] == ['agent', 'list']:
    log = os.environ.get('FAKE_ORCA_LIST_LOG')
    if log:
        with open(log, 'a') as handle:
            handle.write(json.dumps(sys.argv[1:]) + '\\n')
    print(os.environ.get('FAKE_ORCA_AGENTS') or '{"ok": true, "result": {"agents": [], "truncated": false}}', flush=True)
    sys.exit(int(os.environ.get('FAKE_ORCA_LIST_EXIT', '0')))
if sys.argv[1:3] == ['worktree', 'show']:
    selector = sys.argv[sys.argv.index('--worktree') + 1]
    paths = json.loads(os.environ.get('FAKE_ORCA_WORKTREES') or '{}')
    if selector in paths:
        row = paths[selector]
        tree = row if isinstance(row, dict) else {'path': row}
        print(json.dumps({'ok': True, 'result': {'worktree': tree}}), flush=True)
    else:
        print(json.dumps({'ok': False, 'error': {'code': 'selector_not_found'}}), flush=True)
    sys.exit(0)
if sys.argv[1:3] == ['chat', 'rename']:
    Path.home().joinpath('orca-rename-argv.json').write_text(json.dumps(sys.argv[1:]))
    print(os.environ.get('FAKE_ORCA_RENAME_REPLY', '{"ok": true, "result": {"applied": true}}'), flush=True)
    sys.exit(int(os.environ.get('FAKE_ORCA_RENAME_EXIT', '0')))
if sys.argv[1:3] != ['agent', 'launch']:
    Path.home().joinpath('orca-unexpected-argv.json').write_text(json.dumps(sys.argv[1:]))
    sys.exit(99)
Path.home().joinpath('orca-argv.json').write_text(json.dumps(sys.argv[1:]))
if os.environ.get('FAKE_ORCA_INTERRUPT'):
    os.kill(os.getppid(), signal.SIGINT)
if os.environ.get('FAKE_ORCA_DELAY_BEFORE_REPLY') or os.environ.get('FAKE_ORCA_INTERRUPT'):
    time.sleep(30)
if os.environ.get('FAKE_ORCA_WAIT_FOR_RELEASE'):
    while not Path.home().joinpath('orca-release').is_file():
        time.sleep(0.02)
print(os.environ.get('FAKE_ORCA_REPLY', '{"ok": true, "result": {"launch": {"outcome": {"kind": "structured", "handle": "chat_123"}, "prompt": {"outcome": "delivered"}}}}'), flush=True)
if os.environ.get('FAKE_ORCA_INTERRUPT_AFTER_REPLY'):
    os.kill(os.getppid(), signal.SIGINT)
if os.environ.get('FAKE_ORCA_DELAY_AFTER_REPLY'):
    time.sleep(30)
sys.exit(int(os.environ.get('FAKE_ORCA_EXIT', '0')))
''')
    orca.chmod(0o755)

    def call(*args, root=ROOT, cwd=None):
        result = subprocess.run([str(root / 'bin/horcachat'), *args], cwd=cwd or tmp_path,
                                text=True, capture_output=True, timeout=30)
        assert not (tmp_path / 'orca-unexpected-argv.json').exists()
        return result

    return call


@pytest.mark.parametrize(('target', 'orca_agent'), [('agy', 'antigravity'), ('codex', 'codex'),
                                                    ('claude', 'claude')])
def test_chat_plan_is_read_only(relay, tmp_path, monkeypatch, target, orca_agent):
    monkeypatch.setenv('ANTIGRAVITY_CONVERSATION_ID', 'old')
    before = sorted(tmp_path.rglob('*'))
    result = relay(target, 'проверить PR', '--task-id', 'demo', '--board-id', 'record',
                   '--handoff-doc', 'handoff.md', '--dry-run', '--json')
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert plan['target'] == target and plan['orca_agent'] == orca_agent
    assert plan['fresh_chat'] is True and 'cap' not in plan
    assert plan['from_owner'] == 'agy:old'
    shell, prefix, suffix = plan['to_owner'].partition(':handoff-')
    assert shell == target and prefix and len(suffix) == 8 and int(suffix, 16) >= 0
    assert plan['task_id'] == 'demo' and plan['board_id'] == 'record'
    argv = plan['orca_argv']
    assert argv[:7] == [str(tmp_path / 'orca'), 'agent', 'launch', '--agent', orca_agent,
                        '--surface', 'chat']
    assert '--worktree' not in argv and plan['worktree'] is None
    prompt = argv[argv.index('--prompt') + 1]
    assert all(value in prompt for value in ('проверить PR', 'demo', plan['to_owner'], 'handoff.md'))
    assert '--focus' not in argv and argv[-1] == '--json'
    assert sorted(tmp_path.rglob('*')) == before


@pytest.mark.parametrize('wrapped', [False, True])
@pytest.mark.parametrize(('prompt', 'success'), [
    ({'delivery': 'submit', 'outcome': 'journaled', 'messageId': 'msg_1'}, True),
    ({'delivery': 'submit', 'outcome': 'journaled'}, False),
    ({'delivery': 'submit', 'outcome': 'journaled', 'messageId': ''}, False),
    ({'delivery': 'submit', 'outcome': 'journaled', 'messageId': ' \t'}, False),
    (None, False),
    ('delivered', False),
    ({}, False),
    ({'outcome': 'delivered'}, False),
    ({'delivery': 'draft', 'outcome': 'journaled', 'messageId': 'msg_1'}, False),
    ({'delivery': 'submit', 'outcome': 'not-delivered'}, False),
    ({'delivery': 'submit', 'outcome': 'handed-to-terminal'}, False),
])
def test_native_prompt_receipt(relay, monkeypatch, prompt, success, wrapped):
    launch = {'outcome': {'kind': 'structured', 'sessionId': 'session_1', 'handle': 'chat_123'},
              'worktreeId': 'worktree_1'}
    if prompt is not None:
        launch['prompt'] = prompt
    monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps({'ok': True, 'result': {'launch': launch} if wrapped else launch}))
    result = relay('codex', '--json')
    assert (result.returncode == 0) is success, result.stdout + result.stderr


def test_chat_rejects_unknown_target(relay):
    assert relay('unknown').returncode == 2


@pytest.mark.parametrize(('focus', 'reply'), [
    (False, {'result': {'launch': {'outcome': {'kind': 'structured', 'handle': 'chat_123'},
                                  'prompt': {'outcome': 'delivered'}}, 'outcome': {'kind': 'terminal'}}}),
    (True, {'outcome': {'kind': 'chat'}}),
    (True, {'result': {'outcome': {'kind': 'chat'}}, 'outcome': {'kind': 'terminal'}}),
])
def test_chat_launch_uses_chat_surface_and_explicit_focus(relay, tmp_path, monkeypatch, focus, reply):
    monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps({'ok': True, **reply}))
    result = relay('codex', 'продолжить', '--json', *(['--focus'] if focus else []))
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)['ok'] is True
    argv = json.loads((tmp_path / 'orca-argv.json').read_text())
    assert argv[:6] == ['agent', 'launch', '--agent', 'codex', '--surface', 'chat']
    assert argv[-1] == '--json' and '--worktree' not in argv and ('--focus' in argv) == focus


@pytest.mark.parametrize(('reply', 'worktree'), [
    ('{"ok": true, "result": {"places": [{"worktreeId": "repo::/caller"}]}}', 'id:repo::/caller'),
    ('{"ok": true, "result": {"places": [{"worktreeId": "repo::/caller", "place": "chat"}, {"worktreeId": "repo::/caller", "place": "terminal"}]}}', 'id:repo::/caller'),
])
def test_chat_opens_beside_caller_session(relay, tmp_path, monkeypatch, reply, worktree):
    monkeypatch.setenv('ORCA_AGENT_SESSION_ID', 'session-1')
    monkeypatch.setenv('FAKE_ORCA_SHOW_REPLY', reply)
    result = relay('codex', 'продолжить', '--json')
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((tmp_path / 'orca-show-argv.json').read_text()) == [
        'agent', 'show', 'orca_session_id:session-1', '--json']
    argv = json.loads((tmp_path / 'orca-argv.json').read_text())
    assert argv[argv.index('--worktree') + 1] == worktree


@pytest.mark.parametrize(('exit_code', 'reply'), [
    ('0', '{"ok": true, "result": {"places": []}}'),
    ('0', '{"ok": false, "result": {"places": [{"worktreeId": "repo::/caller"}]}}'),
    ('0', 'not JSON'),
    ('9', '{"ok": true, "result": {"places": [{"worktreeId": "repo::/caller"}]}}'),
    ('0', '{"ok": true, "result": {"places": [{"worktreeId": "repo::/one"}, {"worktreeId": "repo::/two"}]}}'),
    ('0', '{"ok": true, "result": {"places": [{"place": "chat"}]}}'),
    ('0', '{"ok": true, "result": {"places": [{"worktreeId": []}]}}'),
    ('0', '{"ok": true, "result": {"places": [{"worktreeId": {}}, {"worktreeId": "repo::/caller"}]}}'),
])
def test_chat_without_caller_place_uses_current_directory(relay, tmp_path, monkeypatch, exit_code, reply):
    monkeypatch.setenv('ORCA_AGENT_SESSION_ID', 'session-1')
    monkeypatch.setenv('FAKE_ORCA_SHOW_EXIT', exit_code)
    monkeypatch.setenv('FAKE_ORCA_SHOW_REPLY', reply)
    result = relay('codex', 'продолжить', '--json')
    assert result.returncode == 0, result.stdout + result.stderr
    argv = json.loads((tmp_path / 'orca-argv.json').read_text())
    assert '--worktree' not in argv


def test_ctrl_c_during_caller_lookup_ends_with_a_receipt_and_no_launch(relay, tmp_path, monkeypatch):
    monkeypatch.setenv('ORCA_AGENT_SESSION_ID', 'session-1')
    monkeypatch.setenv('FAKE_ORCA_SHOW_INTERRUPT', '1')
    result = relay('codex', 'продолжить', '--json')
    assert 'Traceback' not in result.stderr, result.stderr
    assert result.returncode != 0
    assert json.loads(result.stdout)['error'].endswith('interrupted')
    assert (tmp_path / 'orca-show-argv.json').exists()
    assert not (tmp_path / 'orca-argv.json').exists()


def test_chat_dry_run_shows_caller_worktree_selector(relay, monkeypatch):
    monkeypatch.setenv('ORCA_AGENT_SESSION_ID', 'session-1')
    monkeypatch.setenv('FAKE_ORCA_SHOW_REPLY',
                       '{"ok": true, "result": {"places": [{"worktreeId": "repo::/caller"}]}}')
    result = relay('codex', '--dry-run', '--json')
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert plan['worktree'] == 'id:repo::/caller'
    assert plan['orca_argv'][plan['orca_argv'].index('--worktree') + 1] == 'id:repo::/caller'
    monkeypatch.delenv('ORCA_AGENT_SESSION_ID')
    plan = json.loads(relay('codex', '--dry-run', '--json').stdout)
    assert plan['worktree'] is None and '--worktree' not in plan['orca_argv']


# Fresh chat lifecycle. Exercise the real CLI against a disposable Orca double.
# Source closure is always a spy here, never a service or an actual Orca call.


@pytest.fixture
def local_handoff(relay, tmp_path, monkeypatch, capsys):
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    monkeypatch.setattr(sys, 'path', list(sys.path))
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    loader = SourceFileLoader('horcachat_test', str(ROOT / 'bin/horcachat'))
    app = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(app)
    monkeypatch.chdir(tmp_path)
    scheduled = []

    def schedule(cli, source, destination, worktree):
        scheduled.append((cli, source, destination, worktree))
        return {'status': 'scheduled'}

    monkeypatch.setattr(app, 'schedule_source_close', schedule, raising=False)

    def invoke(*args):
        monkeypatch.setattr(sys, 'argv', [str(ROOT / 'bin/horcachat'), *args, '--json'])
        code = app.main()
        output = capsys.readouterr()
        assert not (tmp_path / 'orca-unexpected-argv.json').exists()
        return code, json.loads(output.out)

    return invoke, scheduled


def _source(monkeypatch, provider='codex', *, state='working', neighbors=0):
    source = {'hostId': 'local', 'kind': 'chat', 'orcaSessionId': 'source-1',
              'agent': provider, 'state': state, 'worktreeId': 'repo::workspace',
              'updatedAt': time.time() * 1000}
    monkeypatch.setenv('ORCA_AGENT_SESSION_ID', source['orcaSessionId'])
    monkeypatch.setenv('FAKE_ORCA_SHOW_REPLY', json.dumps({'ok': True, 'result': {
        'orcaSessionId': source['orcaSessionId'], 'kind': 'chat', 'places': [source]}}))
    agents = [source, {'kind': 'terminal'}, *(dict(source, orcaSessionId=f'neighbor-{n}',
                             state='working' if n % 2 else 'done') for n in range(neighbors))]
    monkeypatch.setenv('FAKE_ORCA_AGENTS', json.dumps({'ok': True, 'result': {
        'agents': agents, 'truncated': False}}))


@pytest.mark.parametrize(('target', 'provider'), [('codex', 'codex'), ('agy', 'antigravity'),
                                                  ('claude', 'claude')])
@pytest.mark.parametrize('neighbors', [0, 1, 24])
def test_new_chat_even_when_same_family_is_full(local_handoff, native_chat, owned_task,
                                              tmp_path, monkeypatch, target, provider, neighbors):
    invoke, scheduled = local_handoff
    job, _, _ = owned_task
    owner = native_chat(target, installed=True)
    _source(monkeypatch, provider, neighbors=neighbors)
    code, receipt = invoke(target, 'finish the PR', '--task-id', 'demo', '--board-id', 'record')
    assert code == 0, receipt
    argv = json.loads((tmp_path / 'orca-argv.json').read_text())
    assert argv[:6] == ['agent', 'launch', '--agent', provider, '--surface', 'chat']
    assert argv[argv.index('--worktree') + 1] == 'id:repo::workspace'
    assert 'finish the PR' in argv[argv.index('--prompt') + 1]
    assert not {'--resume', '--session', '--session-id'} & set(argv)
    assert 'commands' not in receipt and receipt['source_close']['status'] == 'scheduled'
    assert scheduled == [(str(tmp_path / 'orca'), 'source-1', 'orca-id', 'repo::workspace')]
    assert json.loads((job / 'owner.json').read_text())['owner'] == owner
    with sqlite3.connect(tmp_path / 'board.db') as db:
        assert db.execute('SELECT owner FROM entries').fetchall() == [(owner,)]
    rename = json.loads((tmp_path / 'orca-rename-argv.json').read_text())
    assert rename[rename.index('--session') + 1] == 'orca-id'


@pytest.mark.parametrize('sid', ['source-1', 'neighbor-0', 'neighbor-1', '', None, 'has spaces'])
def test_nonfresh_or_unknown_destination_never_renames_or_closes(local_handoff, monkeypatch,
                                                               tmp_path, sid):
    invoke, scheduled = local_handoff
    _source(monkeypatch, neighbors=2)
    launch = json.loads(json.dumps(NATIVE_LAUNCH))
    launch['result']['launch']['worktreeId'] = 'repo::workspace'
    launch['result']['launch']['outcome']['sessionId'] = sid
    monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps(launch))
    code, receipt = invoke('codex', 'handoff')
    assert code != 0 and receipt['ok'] is False
    assert not scheduled and not (tmp_path / 'orca-rename-argv.json').exists()


@pytest.mark.parametrize(('snapshot', 'exit_code'), [
    ('not JSON', '0'), ('{}', '0'), ('{"ok":false}', '0'),
    ('{"ok":true,"result":{"agents":[],"truncated":true}}', '0'),
    ('{"ok":true,"result":{"agents":[],"truncated":false}}', '1'),
])
def test_incomplete_snapshot_stops_before_transfers(local_handoff, owned_task, tmp_path,
                                                   monkeypatch, snapshot, exit_code):
    invoke, scheduled = local_handoff
    job, journal, board = owned_task
    monkeypatch.setenv('FAKE_ORCA_AGENTS', snapshot)
    monkeypatch.setenv('FAKE_ORCA_LIST_EXIT', exit_code)
    code, receipt = invoke('claude', '--task-id', 'demo', '--board-id', 'record')
    assert code != 0 and receipt['ok'] is False
    assert not scheduled and not (tmp_path / 'orca-argv.json').exists()
    assert not (job / 'owner.json').exists() and not journal.exists()
    assert 'claude:old' in board('ls')


@pytest.mark.parametrize('fault', ['delivery', 'reused', 'board-conflict'])
def test_failed_handoff_keeps_source_open(local_handoff, owned_task, native_chat,
                                         tmp_path, monkeypatch, fault):
    invoke, scheduled = local_handoff
    job, _, board = owned_task
    owner = native_chat('codex', installed=True)
    _source(monkeypatch, 'claude', neighbors=1)
    if fault == 'board-conflict':
        board('register', '--kind', 'codex-session', '--id', owner, '--owner', 'claude:other')
    elif fault == 'delivery':
        reply = json.loads(os.environ['FAKE_ORCA_REPLY'])
        reply['result']['prompt']['outcome'] = 'not-delivered'
        monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps(reply))
    else:
        snapshot = json.loads(os.environ['FAKE_ORCA_AGENTS'])
        snapshot['result']['agents'][1]['orcaSessionId'] = 'orca-id'
        monkeypatch.setenv('FAKE_ORCA_AGENTS', json.dumps(snapshot))
    code, receipt = invoke('codex', 'handoff', '--task-id', 'demo', '--board-id', 'record')
    assert code != 0 and receipt['ok'] is False
    assert not scheduled and not (tmp_path / 'orca-rename-argv.json').exists()
    assert all(receipt['rollback'][key]['ok'] for key in ('hw-run', 'hw-board'))
    assert json.loads((job / 'owner.json').read_text())['owner'] == 'claude:old'
    with sqlite3.connect(tmp_path / 'board.db') as db:
        assert db.execute("SELECT owner FROM entries WHERE id='record'").fetchone() == ('claude:old',)


def test_dry_run_does_not_close_or_contact_neighbors(local_handoff, tmp_path, monkeypatch):
    invoke, scheduled = local_handoff
    _source(monkeypatch, neighbors=24)
    code, plan = invoke('codex', '--dry-run')
    assert code == 0 and plan['fresh_chat'] is True and 'cap' not in plan
    assert not scheduled and not (tmp_path / 'orca-argv.json').exists()


@pytest.mark.parametrize('case', ['no-source', 'legacy-receipt'])
def test_close_requires_both_chat_identities(local_handoff, monkeypatch, case):
    invoke, scheduled = local_handoff
    if case == 'no-source':
        monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps(NATIVE_LAUNCH))
    else:
        _source(monkeypatch, neighbors=1)
    code, receipt = invoke('codex', 'handoff')
    assert code == 0 and receipt['source_close']['status'] == 'skipped'
    assert not scheduled


def test_shared_horcachat_skill_describes_fresh_chat_and_sender_close():
    skill = (ROOT / 'skills/own/horcachat/SKILL.md').read_text(encoding='utf-8')
    assert 'fresh' in skill and 'source_close' in skill
    assert 'hw-peers send' not in skill


NATIVE_LAUNCH = {'ok': True, 'result': {'launch': {
    'outcome': {'kind': 'structured', 'sessionId': 'session_1', 'handle': 'chat_123'},
    'worktreeId': 'worktree_1',
    'prompt': {'delivery': 'submit', 'outcome': 'journaled', 'messageId': 'msg_1'}}}}



EXPLICIT_TREE = {'id': 'repo::/other', 'repoId': 'repo', 'path': '/other',
                 'hostId': 'local', 'isBare': False, 'isArchived': False}
EXPLICIT_SELECTOR = 'id:' + EXPLICIT_TREE['id']


def test_explicit_worktree_preview(relay, tmp_path, monkeypatch):
    _source(monkeypatch)
    monkeypatch.setenv('FAKE_ORCA_WORKTREES', json.dumps({EXPLICIT_SELECTOR: EXPLICIT_TREE}))
    result = relay('codex', 'check another project', '--worktree', EXPLICIT_SELECTOR, '--dry-run', '--json')
    assert result.returncode == 0, result.stderr + result.stdout
    plan = json.loads(result.stdout)
    argv = plan['orca_argv']
    assert plan['worktree'] == EXPLICIT_SELECTOR
    assert argv.count('--worktree') == 1 and argv[argv.index('--worktree') + 1] == EXPLICIT_SELECTOR
    assert not (tmp_path / 'orca-argv.json').exists()


@pytest.mark.parametrize('received', ['repo::/other', 'repo::workspace', None])
def test_explicit_worktree_requires_matching_receipt(local_handoff, monkeypatch, tmp_path, received):
    invoke, scheduled = local_handoff
    _source(monkeypatch)
    monkeypatch.setenv('FAKE_ORCA_WORKTREES', json.dumps({EXPLICIT_SELECTOR: EXPLICIT_TREE}))
    reply = json.loads(json.dumps(NATIVE_LAUNCH))
    reply['result']['launch']['worktreeId'] = received
    monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps(reply))
    code, receipt = invoke('codex', 'check another project', '--worktree', EXPLICIT_SELECTOR)
    argv = json.loads((tmp_path / 'orca-argv.json').read_text())
    assert argv[argv.index('--worktree') + 1] == EXPLICIT_SELECTOR
    assert not scheduled
    success = received == EXPLICIT_TREE['id']
    assert (code == 0) == success, receipt
    assert (tmp_path / 'orca-rename-argv.json').exists() == success


@pytest.mark.parametrize('change', [None, {'isArchived': True}, {'isBare': True},
                                    {'hostId': 'ssh:remote'}, {'id': 'repo::/elsewhere'},
                                    {'repoId': 'elsewhere'}, {'path': '/elsewhere'}])
def test_explicit_worktree_rejects_unverified_target(relay, tmp_path, monkeypatch, change):
    _source(monkeypatch)
    trees = {} if change is None else {EXPLICIT_SELECTOR: {**EXPLICIT_TREE, **change}}
    monkeypatch.setenv('FAKE_ORCA_WORKTREES', json.dumps(trees))
    result = relay('codex', 'check another project', '--worktree', EXPLICIT_SELECTOR, '--json')
    assert result.returncode != 0 and 'Traceback' not in result.stderr
    assert not (tmp_path / 'orca-argv.json').exists()


def test_explicit_same_worktree_preserves_source(local_handoff, monkeypatch):
    invoke, scheduled = local_handoff
    _source(monkeypatch)
    snapshot = json.loads(os.environ['FAKE_ORCA_AGENTS'])
    snapshot['result']['agents'][0]['worktreeId'] = EXPLICIT_TREE['id']
    monkeypatch.setenv('FAKE_ORCA_AGENTS', json.dumps(snapshot))
    monkeypatch.setenv('FAKE_ORCA_WORKTREES', json.dumps({EXPLICIT_SELECTOR: EXPLICIT_TREE}))
    reply = json.loads(json.dumps(NATIVE_LAUNCH))
    reply['result']['launch']['worktreeId'] = EXPLICIT_TREE['id']
    monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps(reply))
    code, receipt = invoke('codex', 'separate', '--worktree', EXPLICIT_SELECTOR)
    assert code == 0 and not scheduled
    assert receipt['source_close'] == {'status': 'skipped', 'reason': 'separate_chat'}


@pytest.mark.parametrize('flag', ['--task-id', '--board-id', '--from-owner', '--to-owner'])
def test_explicit_worktree_cannot_move_ownership(relay, tmp_path, monkeypatch, flag):
    monkeypatch.setenv('FAKE_ORCA_WORKTREES', json.dumps({EXPLICIT_SELECTOR: EXPLICIT_TREE}))
    result = relay('codex', 'check another project', '--worktree', EXPLICIT_SELECTOR,
                   flag, 'demo', '--dry-run', '--json')
    assert result.returncode != 0 and 'Traceback' not in result.stderr
    assert not (tmp_path / 'orca-argv.json').exists()


@pytest.mark.parametrize(('args', 'name'), [
    (('Смена модели в чате',), 'Смена модели в чате'),
    (('Смена модели\nвторая строка не входит',), 'Смена модели'),
    (('длинный фокус ' * 8,), None),
    (('фокус', '--name', '  Ревью   PR 825 '), 'Ревью PR 825'),
])
def test_chat_success_names_the_new_chat(relay, tmp_path, monkeypatch, args, name):
    monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps(NATIVE_LAUNCH))
    result = relay('codex', *args, '--json')
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads(result.stdout)
    argv = json.loads((tmp_path / 'orca-rename-argv.json').read_text())
    assert argv[:4] == ['chat', 'rename', '--session', 'session_1'] and argv[-1] == '--json'
    given = argv[argv.index('--name') + 1]
    if name is None:
        assert len(given) <= 48 and given.endswith('…') and given.startswith('длинный фокус')
    else:
        assert given == name
    assert receipt['chat_name'] == {'ok': True, 'name': given}


@pytest.mark.parametrize(('reply', 'exit_code'), [
    ('{"ok": false, "error": {"code": "session_not_found"}}', 1),
    ('{"ok": true, "result": {"applied": false}}', 0),
    ('not json', 0),
])
def test_chat_name_failure_keeps_successful_handoff(relay, tmp_path, monkeypatch, reply, exit_code):
    monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps(NATIVE_LAUNCH))
    monkeypatch.setenv('FAKE_ORCA_RENAME_REPLY', reply)
    monkeypatch.setenv('FAKE_ORCA_RENAME_EXIT', str(exit_code))
    result = relay('codex', 'суть задачи', '--json')
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)['chat_name']['ok'] is False


def test_chat_without_focus_or_name_is_not_renamed(relay, tmp_path, monkeypatch):
    monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps(NATIVE_LAUNCH))
    result = relay('codex', '--json')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'chat_name' not in json.loads(result.stdout)
    assert not (tmp_path / 'orca-rename-argv.json').exists()


def test_chat_failed_launch_is_not_renamed(relay, tmp_path, monkeypatch):
    monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps({'ok': True, 'outcome': {'kind': 'terminal'}}))
    result = relay('codex', 'суть задачи', '--json')
    assert result.returncode != 0
    assert not (tmp_path / 'orca-rename-argv.json').exists()


def test_chat_dry_run_shows_chat_name(relay):
    result = relay('claude', 'Имена сессий по сути', '--dry-run', '--json')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['chat_name'] == 'Имена сессий по сути'


def test_shared_horcachat_skill_names_chats_and_switches_model_in_place():
    skill = (ROOT / 'skills/own/horcachat/SKILL.md').read_text(encoding='utf-8')
    assert '`chat_name`' in skill and 'orca chat rename' in skill
    assert 'hw-chat model' in skill and 'in_place_unsupported' in skill

@pytest.mark.parametrize('selector', ['selected', 'repo::/other', 'id:repo::relative', 'id:repo::/a\nb'])
def test_chat_rejects_worktree_option(relay, selector):
    result = relay('codex', '--worktree', selector)
    assert result.returncode == 2
    assert '--worktree' in result.stderr


@pytest.fixture
def owned_task(relay, tmp_path, monkeypatch):
    monkeypatch.setenv('HW_RUN_OWNER', 'claude:old')
    state = tmp_path / 'state/hw-run'
    jobs = state / 'jobs'
    jobs.mkdir(parents=True, mode=0o700)
    job = jobs / 'job-one'
    job.mkdir(mode=0o700)
    (job / 'request.json').write_text(json.dumps({'task_id': 'demo', 'owner': 'claude:old'}))
    (job / 'status.json').write_text(json.dumps({'state': 'running', 'runner_pid': os.getpid(),
                                                'owner': 'claude:old', 'task_id': 'demo'}))

    def board(*args):
        result = subprocess.run([str(ROOT / 'bin/hw-board'), *args], cwd=tmp_path,
                                text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
        return result.stdout

    board('register', '--kind', 'claude-session', '--id', 'record', '--owner', 'claude:old',
          '--claim', 'demo:branch')
    return job, state / 'handoffs.jsonl', board


@pytest.mark.parametrize(('exit_code', 'reply', 'handle', 'cleanup'), [
    ('9', '{"ok": true, "surface": "chat"}', None, None),
    ('0', '{"ok": true, "surface": "chat"}', None, None),
    ('0', '{"ok": true, "result": {"launch": {"outcome": {"kind": "terminal", "handle": "term_999"}}}}',
     'term_999', 'terminal'),
    ('9', '{"ok": false, "result": {"launch": {"outcome": {"kind": "terminal", "handle": "term_999"}}}}',
     'term_999', 'terminal'),
    ('0', '{"ok": true, "result": {"launch": {"outcome": {"kind": "structured", "handle": "chat_123"},'
          ' "prompt": {"outcome": "failed"}}}}', 'chat_123', 'chat'),
    ('0', '{"ok": true, "result": {"launch": {"outcome": {"kind": "unknown", "handle": "term_999"},'
          ' "prompt": {"outcome": "accepted"}}}}', 'term_999', 'terminal'),
    ('0', '{"ok": true, "result": {"launch": {"outcome": {"kind": "structured"},'
          ' "prompt": {"outcome": "unexpected"}}}}', None, None),
    ('0', 'not JSON', None, None),
    ('0', '{"ok": "true", "outcome": {"kind": "chat"}}', None, None),
    ('0', '{"ok": true, "result": {"launch": {"outcome": {}}, "outcome": {"kind": "chat"}}}', None, None),
    ('0', '{"ok": true, "result": {"launch": {"outcome": null}, "outcome": {"kind": "chat"}}}', None, None),
    ('0', '{"ok": true, "outcome": {"kind": "unknown"}}', None, None),
])
def test_chat_failure_restores_task_and_board(relay, owned_task, monkeypatch, tmp_path,
                                              exit_code, reply, handle, cleanup):
    monkeypatch.setenv('FAKE_ORCA_EXIT', exit_code)
    monkeypatch.setenv('FAKE_ORCA_REPLY', reply)
    receipt = assert_full_rollback(relay, owned_task, tmp_path)
    assert receipt['orphan_handle'] == handle
    assert receipt['orphan_cleanup'] == (None if cleanup is None else
                                        f'manual_required: close the {cleanup} tab in the Orca UI')


@pytest.mark.parametrize(('setting', 'value', 'error', 'handle'), [
    ('FAKE_ORCA_DELAY_BEFORE_REPLY', '1', 'launch timed out', None),
    ('FAKE_ORCA_DELAY_AFTER_REPLY', '1', 'launch timed out', 'chat_123'),
    ('FAKE_ORCA_INTERRUPT', '1', 'interrupted', None),
])
def test_orca_exception_restores_task_and_board(relay, owned_task, monkeypatch, tmp_path,
                                                setting, value, error, handle):
    monkeypatch.setenv('HORCACHAT_LAUNCH_TIMEOUT', '1')
    monkeypatch.setenv(setting, value)
    receipt = assert_full_rollback(relay, owned_task, tmp_path)
    assert receipt['error'] == 'orca: ' + error
    assert receipt['orphan_handle'] == handle
    if handle is not None:
        assert receipt['orphan_cleanup'] == 'manual_required: close the chat tab in the Orca UI'
    elif error == 'launch timed out':
        assert receipt['orphan_cleanup'] == 'manual_required: inspect Orca UI for an unknown tab and close it if created'
    else:
        assert receipt['orphan_cleanup'] is None


def test_orca_cancel_preserves_already_printed_handle(relay, owned_task, monkeypatch, tmp_path):
    monkeypatch.setenv('FAKE_ORCA_INTERRUPT_AFTER_REPLY', '1')
    monkeypatch.setenv('FAKE_ORCA_DELAY_AFTER_REPLY', '1')
    receipt = assert_full_rollback(relay, owned_task, tmp_path)
    assert receipt['error'] == 'orca: interrupted'
    assert receipt['orphan_handle'] == 'chat_123'
    assert receipt['orphan_cleanup'] == 'manual_required: close the chat tab in the Orca UI'


def test_invalid_timeout_is_rejected_before_handoff(relay, owned_task, monkeypatch, tmp_path):
    job, journal, _ = owned_task
    monkeypatch.setenv('HORCACHAT_LAUNCH_TIMEOUT', 'invalid')
    before = {path: path.read_bytes() for path in job.iterdir()}
    result = relay('agy', '--task-id', 'demo', '--board-id', 'record', '--json')
    assert result.returncode == 1
    assert {path: path.read_bytes() for path in job.iterdir()} == before
    assert not journal.exists()
    assert not (tmp_path / 'orca-argv.json').exists()


@pytest.mark.parametrize('board_status', ['running', 'closed', 'expired'])
def test_interrupt_after_board_write_compensates_before_launch(relay, owned_task, tmp_path, board_status):
    _, _, board_cli = owned_task
    if board_status == 'closed':
        board_cli('close', 'record', '--owner', 'claude:old')
    elif board_status == 'expired':
        with sqlite3.connect(tmp_path / 'board.db') as conn:
            conn.execute('UPDATE entries SET heartbeat=? WHERE id=?', (time.time() - 1801, 'record'))
    # Deliver SIGINT after the real board mutation but before its receipt reaches horcachat.
    root = tmp_path / 'checkout'
    (root / 'bin').mkdir(parents=True)
    shutil.copy2(ROOT / 'bin/horcachat', root / 'bin/horcachat')
    board = root / 'tools/hw-board/hw_board.py'
    board.parent.mkdir(parents=True)
    (root / 'tools/hw-run').symlink_to(ROOT / 'tools/hw-run', target_is_directory=True)
    board.write_text(f'''import os, signal, subprocess, sys
result = subprocess.run([sys.executable, {str(ROOT / 'tools/hw-board/hw_board.py')!r}, *sys.argv[1:]],
                        capture_output=True)
if result.returncode == 0 and '--restore-status' not in sys.argv:
    os.kill(os.getppid(), signal.SIGINT)
sys.stdout.buffer.write(result.stdout)
sys.exit(result.returncode)
''')
    receipt = assert_full_rollback(relay, owned_task, tmp_path, root=root, stage='hw-board')
    assert receipt['error'] == 'hw-board: interrupted'
    assert not (tmp_path / 'orca-argv.json').exists()


def assert_full_rollback(relay, owned_task, tmp_path, *, root=ROOT, stage='orca'):
    job, journal, board = owned_task
    db = tmp_path / 'board.db'
    with sqlite3.connect(db) as conn:
        before = conn.execute('SELECT * FROM entries').fetchall()
    result = relay('agy', '--task-id', 'demo', '--board-id', 'record', '--to-owner', 'agy:new', '--json', root=root)
    assert result.returncode == 1, result.stdout + result.stderr
    receipt = json.loads(result.stdout)
    assert receipt['ok'] is False and receipt['error'].startswith(stage + ':')
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT * FROM entries').fetchall() == before
    assert list(receipt['rollback']) == ['hw-board', 'hw-run']
    assert all(step['ok'] for step in receipt['rollback'].values())
    for name in ('request.json', 'status.json', 'owner.json'):
        assert json.loads((job / name).read_text())['owner'] == 'claude:old'
    board_row = board('ls').splitlines()[1].split(' | ')
    assert (board_row[0], board_row[5], board_row[-1]) == ('claude-session', 'claude:old', 'demo:branch')
    forward, backward = map(json.loads, journal.read_text().splitlines())
    assert forward['to_owner'] == backward['from_owner'] == 'agy:new'
    assert backward['to_owner'] == 'claude:old' and backward['reason'] == 'rollback'
    return receipt


def test_board_refusal_restores_task_without_launch(relay, owned_task, tmp_path):
    job, journal, _ = owned_task
    result = relay('codex', '--task-id', 'demo', '--board-id', 'missing', '--json')
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt['error'].startswith('hw-board:') and receipt['rollback']['hw-run']['ok']
    assert json.loads((job / 'owner.json').read_text())['owner'] == 'claude:old'
    assert json.loads(journal.read_text().splitlines()[-1])['reason'] == 'rollback'
    assert not (tmp_path / 'orca-argv.json').exists()


def test_task_refusal_stops_before_board_and_launch(relay, owned_task, tmp_path):
    job, journal, board = owned_task
    result = relay('codex', '--task-id', 'demo', '--board-id', 'record',
                   '--from-owner', 'codex:foreign', '--json')
    assert result.returncode != 0
    assert json.loads(result.stdout)['error'].startswith('hw-run:')
    assert not (job / 'owner.json').exists() and not journal.exists()
    assert 'claude:old' in board('ls') and not (tmp_path / 'orca-argv.json').exists()


def test_chat_success_leaves_both_transfers_in_place(relay, owned_task, tmp_path):
    job, journal, board = owned_task
    doc = tmp_path / 'handoff.md'
    doc.write_text('проверена ветка')
    result = relay('codex', '--task-id', 'demo', '--board-id', 'record', '--to-owner', 'codex:new',
                   '--handoff-doc', str(doc), '--json')
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((job / 'owner.json').read_text())['owner'] == 'codex:new'
    board_row = board('ls').splitlines()[1].split(' | ')
    assert (board_row[0], board_row[5]) == ('codex-session', 'codex:new')
    record = json.loads(journal.read_text())
    assert record['note_path'].endswith('.md')  # the shared redactor may also mask a temp path
    assert record['note_sha256'] == hashlib.sha256(doc.read_bytes()).hexdigest()
    assert 'note' not in record
    argv = json.loads((tmp_path / 'orca-argv.json').read_text())
    assert '--worktree' not in argv


@pytest.fixture
def native_chat(relay, tmp_path, monkeypatch):
    def setup(target, *, ready=True, installed=False, process=None):
        profile = tmp_path / 'orca-profile'
        monkeypatch.setenv('ORCA_USER_DATA_PATH', str(profile))
        session, worktree = 'orca-id', 'repo::workspace'
        provider_id = 'provider-id'
        handle = {'provider': target, 'threadId' if target == 'codex' else 'sessionId': provider_id}
        agent = 'antigravity' if target == 'agy' else target
        if installed:
            transport = {'codex': 'codex-app-server', 'claude': 'claude-sdk', 'agy': 'acp'}[target]
            handle = {'transport': transport, 'agent': agent, 'nativeId': provider_id}
        record = {
            'schemaVersion': 2, 'sessionId': session, 'provider': agent,
            'location': {'workspaceId': worktree, 'executionHostId': 'local', 'wslDistro': None},
            'providerHandleChain': [{'linkId': 'link', 'mintedAtFence': 1, 'handle': handle}],
            'lease': {'sessionId': session, 'claimStatus': 'live' if ready else 'reserved',
                      'runtimeKind': 'native', 'runtimeFence': 1, 'provenHandleLinkId': 'link',
                      'ownerProcess': process},
        }
        if installed:
            profile.mkdir(mode=0o700)
            with sqlite3.connect(profile / 'agent-session-domain.db') as c:
                c.execute('''CREATE TABLE agent_session_records (
                    session_id TEXT PRIMARY KEY, record_json TEXT NOT NULL,
                    adopted_native_id TEXT GENERATED ALWAYS AS (
                        CASE WHEN json_valid(record_json) THEN
                        json_extract(record_json,'$.providerHandleChain[#-1].handle.nativeId') END) VIRTUAL)''')
                c.execute('INSERT INTO agent_session_records VALUES (?,?)', (session, json.dumps(record)))
        else:
            store = profile / 'agent-sessions/agent-sessions.json'
            store.parent.mkdir(parents=True, mode=0o700)
            store.write_text(json.dumps({'schemaVersion': 2, 'hostId': 'local', 'records': {session: record}}))
            store.chmod(0o600)
        launch = {'worktreeId': worktree, 'outcome': {'kind': 'structured', 'sessionId': session,
                                                    'handle': 'agent-session:orca-id'},
                  'prompt': {'delivery': 'submit', 'outcome': 'journaled', 'messageId': 'launch-msg'}}
        monkeypatch.setenv('FAKE_ORCA_REPLY', json.dumps({'ok': True, 'result': launch if installed else {'launch': launch}}))
        return f'{target}:{provider_id}'
    return setup


@pytest.mark.parametrize(('target', 'installed'), [('codex', False), ('claude', False), ('agy', True),
                                                   ('codex', True), ('claude', True)])
def test_native_task_continues_as_actual_provider(relay, owned_task, native_chat, tmp_path, target, installed):
    job, _, _ = owned_task
    owner = native_chat(target, installed=installed)
    result = relay(target, '--task-id', 'demo', '--json')
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((job / 'owner.json').read_text())['owner'] == owner
    env = receiver_env(tmp_path, ORCA_AGENT_SESSION_ID='orca-id')
    for _ in range(2):
        viewed = subprocess.run([str(ROOT / 'bin/hw-run'), 'list', '--task', 'demo'], env=env,
                                capture_output=True, text=True, check=True, cwd=tmp_path)
        assert [(row['owner'], row['mine']) for row in json.loads(viewed.stdout)['jobs']] == [(owner, True)]
    env['ORCA_AGENT_SESSION_ID'] = 'another-orca-id'
    native_var = {'agy': 'ANTIGRAVITY_CONVERSATION_ID', 'claude': 'CLAUDE_CODE_SESSION_ID',
                  'codex': 'CODEX_THREAD_ID'}[target]
    for native_id in ('unrelated-provider', 'provider-id'):  # wrong Orca id, even with inherited native env
        wrong = subprocess.run([str(ROOT / 'bin/hw-run'), 'list', '--task', 'demo'],
                               env={**env, native_var: native_id}, capture_output=True, text=True,
                               check=True, cwd=tmp_path)
        assert json.loads(wrong.stdout)['jobs'][0]['mine'] is False


def receiver_env(tmp_path, **identity):
    env = {**os.environ, 'HW_RUN_JOBS': str(tmp_path / 'state/hw-run/jobs'), **identity}
    env.pop('HW_RUN_OWNER', None)
    return env


def test_native_failed_startup_restores_task_and_board(relay, owned_task, native_chat, tmp_path, monkeypatch):
    native_chat('agy', ready=False, installed=True)
    monkeypatch.setenv('HORCACHAT_LAUNCH_TIMEOUT', '1')
    receipt = assert_full_rollback(relay, owned_task, tmp_path)
    assert 'identity' in receipt['error']
    with sqlite3.connect(tmp_path / 'board.db') as c:
        assert c.execute('SELECT owner FROM chat_adoptions').fetchall() == []


@pytest.mark.skipif(sys.platform != 'linux', reason='Orca source checkout proves process ancestry via /proc on Linux')
def test_fresh_native_process_without_identity_env_adopts_only_its_lease(relay, owned_task, native_chat, tmp_path):
    pid = os.getpid()
    boot = int(next(line.split()[1] for line in Path('/proc/stat').read_text().splitlines() if line.startswith('btime ')))
    ticks = int(Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[19])
    start = boot * 1000 + ticks * 1000 // os.sysconf('SC_CLK_TCK')
    owner = native_chat('claude', process={'pid': pid, 'processStartTimeMs': start})
    result = relay('claude', '--task-id', 'demo', '--json')
    assert result.returncode == 0, result.stdout
    command = [str(ROOT / 'bin/hw-run'), 'list', '--task', 'demo']
    env = receiver_env(tmp_path)
    listing = subprocess.run(command, env=env, capture_output=True, text=True, check=True)
    assert [(row['owner'], row['mine']) for row in json.loads(listing.stdout)['jobs']] == [(owner, True)]
    path = tmp_path / 'orca-profile/agent-sessions/agent-sessions.json'
    store = json.loads(path.read_text())
    store['records']['orca-id']['lease']['ownerProcess']['processStartTimeMs'] -= 5000
    path.write_text(json.dumps(store))
    listing = subprocess.run(command, env=env, capture_output=True, text=True, check=True)
    assert json.loads(listing.stdout)['jobs'][0]['mine'] is False


def test_first_native_operations_wait_and_board_claims_follow(owned_task, native_chat, tmp_path, monkeypatch):
    _, _, board = owned_task
    owner = native_chat('codex', ready=False, installed=True)
    board('claim', 'demo:lease', '--owner', 'record')
    monkeypatch.setenv('FAKE_ORCA_WAIT_FOR_RELEASE', '1')
    monkeypatch.setenv('HORCACHAT_LAUNCH_TIMEOUT', '10')
    env = receiver_env(tmp_path, CODEX_THREAD_ID='provider-id', ORCA_AGENT_SESSION_ID='orca-id')
    relay_argv = [str(ROOT / 'bin/horcachat'), 'codex', '--task-id', 'demo', '--board-id', 'record', '--json']
    board_argv = [str(ROOT / 'bin/hw-board')]
    hook = [sys.executable, '-B', str(ROOT / 'tools/hw-board/session_hook.py')]

    def send_hook(event):
        data = {'session_id': 'provider-id', 'hook_event_name': event, 'cwd': str(tmp_path)}
        result = subprocess.run(hook, env=env, input=json.dumps(data), capture_output=True, text=True, check=True)
        assert result.stderr == ''

    with subprocess.Popen(relay_argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as launch:
        deadline = time.monotonic() + 8
        while not (tmp_path / 'orca-argv.json').exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (tmp_path / 'orca-argv.json').exists()
        send_hook('SessionStart')  # the actual native id is registered before Orca returns
        board('claim', 'demo:receiver', '--owner', owner)
        with (subprocess.Popen([str(ROOT / 'bin/hw-run'), 'list', '--task', 'demo'], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as listing,
              subprocess.Popen([*board_argv, 'claim', 'demo:next'], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True) as claim):
            try:
                for process in (listing, claim):
                    with pytest.raises(subprocess.TimeoutExpired):
                        process.wait(timeout=0.25)
            finally:
                (tmp_path / 'orca-release').touch()
            with pytest.raises(subprocess.TimeoutExpired):
                launch.wait(timeout=0.25)  # a journaled prompt does not prove a live recipient
            with sqlite3.connect(tmp_path / 'orca-profile/agent-session-domain.db') as c:
                c.execute('''UPDATE agent_session_records SET record_json=json_set(
                    record_json, '$.lease.claimStatus', 'live')''')
            out, err = launch.communicate(timeout=10)
            assert launch.returncode == 0, out + err
            out, err = listing.communicate(timeout=10)
            assert listing.returncode == 0 and json.loads(out)['jobs'][0]['mine'] is True, err
            out, err = claim.communicate(timeout=10)
            assert claim.returncode == 0 and out.strip().endswith(owner), err
    send_hook('SessionStart')  # re-registering cannot erase inherited claims
    with sqlite3.connect(tmp_path / 'board.db') as c:
        c.execute('UPDATE entries SET heartbeat=1 WHERE id=?', (owner,))
    send_hook('PostToolUse')
    with sqlite3.connect(tmp_path / 'board.db') as c:
        assert c.execute('SELECT id,owner,kind,claims FROM entries').fetchall() == [
            (owner, owner, 'codex-session', '["demo:branch"]')]
        assert c.execute('SELECT entity,owner FROM claims ORDER BY entity').fetchall() == [
            ('demo:lease', owner), ('demo:next', owner), ('demo:receiver', owner)]
        assert c.execute('SELECT heartbeat FROM entries').fetchone()[0] > 1
        assert c.execute('SELECT task,orca_id,worktree,owner,message_id FROM chat_adoptions').fetchall() == [
            ('demo', 'orca-id', 'repo::workspace', owner, 'launch-msg')]
    wrong = subprocess.run([*board_argv, 'heartbeat'], env=receiver_env(tmp_path, CODEX_THREAD_ID='different'),
                           capture_output=True, text=True)
    assert wrong.returncode == 2


@pytest.mark.parametrize('window', [
    'begin-commit', 'before-confirm-commit', 'confirm-commit', 'before-receipt', 'confirm-lock',
])
def test_native_adoption_sigint_preserves_consistent_receipt(relay, owned_task, native_chat, tmp_path, window):
    job, journal, board = owned_task
    owner = native_chat('agy', installed=True)
    board('claim', 'demo:lease', '--owner', 'record')
    db = tmp_path / 'board.db'
    with sqlite3.connect(db) as conn:
        previous = conn.execute('SELECT * FROM entries').fetchall()
    wrapper = tmp_path / 'interrupt.py'
    wrapper.write_text(f'''import builtins, os, runpy, signal, sqlite3, sys
from pathlib import Path
window = {window!r}
connect = sqlite3.connect
writes = 0

class BoardConnection(sqlite3.Connection):
    phase = reader = None

    def execute(self, sql, *args):
        if self.reader is not None and sql.startswith('UPDATE '):
            Path('changed-without-commit-lock').touch()
        result = super().execute(sql, *args)
        if 'INSERT INTO chat_adoptions' in sql:
            self.phase = 'begin-commit'
        elif 'UPDATE chat_adoptions SET' in sql:
            self.phase = 'confirm-commit'
            if window == 'before-confirm-commit':
                os.kill(os.getpid(), signal.SIGINT)
        elif 'DELETE FROM chat_adoptions' in sql and window == 'before-confirm-commit':
            # A second Ctrl-C after deleting the pending row must not interrupt cleanup.
            os.kill(os.getpid(), signal.SIGINT)
        return result

    def commit(self):
        super().commit()
        if self.phase == window:
            os.kill(os.getpid(), signal.SIGINT)

    def close(self):
        super().close()
        if self.reader is not None:
            self.reader.close()

def with_interrupt(path, *args, **kwargs):
    global writes
    if 'board.db?mode=rw' not in path:
        return connect(path, *args, **kwargs)
    writes += 1
    kwargs['factory'] = BoardConnection
    if writes == 2 and window == 'confirm-lock':
        kwargs['timeout'] = 0.1
        conn = connect(path, *args, **kwargs)
        conn.reader = connect(path.replace('?mode=rw', '?mode=ro'), uri=True)
        conn.reader.execute('BEGIN')
        conn.reader.execute('SELECT id FROM entries').fetchall()
        return conn
    return connect(path, *args, **kwargs)

sqlite3.connect = with_interrupt
if window == 'before-receipt':
    report = builtins.print
    def interrupt_report(*args, **kwargs):
        if 'launch-msg' in str(args[0]):
            os.kill(os.getpid(), signal.SIGINT)
        report(*args, **kwargs)
    builtins.print = interrupt_report
script = {str(ROOT / 'bin/horcachat')!r}
sys.argv = [script, *sys.argv[1:]]
runpy.run_path(script, run_name='__main__')
''')
    result = subprocess.run([sys.executable, '-B', str(wrapper), 'agy', '--task-id', 'demo',
                             '--board-id', 'record', '--to-owner', 'agy:new', '--json'], cwd=tmp_path,
                            text=True, capture_output=True, timeout=15)
    receipt = json.loads(result.stdout)
    transitions = [json.loads(line) for line in journal.read_text().splitlines()]
    owners = {json.loads((job / name).read_bytes())['owner'] for name in ('owner.json', 'request.json', 'status.json')}
    with sqlite3.connect(db) as conn:
        rows = conn.execute('SELECT * FROM entries').fetchall()
        claims = conn.execute('SELECT entity,owner FROM claims').fetchall()
        adopted = conn.execute('SELECT orca_id,owner,message_id FROM chat_adoptions').fetchall()
    if window in ('confirm-commit', 'before-receipt'):
        assert result.returncode == 0 and receipt['ok'] is True, result.stderr
        assert [row['to_owner'] for row in transitions] == ['agy:new', owner]
        assert owners == {owner} and len(rows) == 1 and rows[0][0] == rows[0][6] == owner
        assert claims == [('demo:lease', owner)]
        assert adopted == [('orca-id', owner, 'launch-msg')]
    else:
        error = 'adoption: OperationalError' if window == 'confirm-lock' else ': interrupted'
        assert result.returncode == 1 and receipt['error'].endswith(error), result.stderr
        assert not (tmp_path / 'changed-without-commit-lock').exists()
        assert set(receipt['rollback']) == {'hw-board', 'hw-run'}
        assert all(step['ok'] for step in receipt['rollback'].values())
        assert owners == {'claude:old'} and rows == previous and claims == [('demo:lease', 'record')]
        assert adopted == [] and transitions[-1]['to_owner'] == 'claude:old'
        if window == 'begin-commit':
            assert [row['to_owner'] for row in transitions] == ['agy:new', 'claude:old']
            assert not (tmp_path / 'orca-argv.json').exists()
        else:
            assert [row['to_owner'] for row in transitions] == ['agy:new', owner, 'claude:old']
            assert receipt['orphan_handle'] == 'agent-session:orca-id'


def test_repeated_launch_receipt_cannot_rebind_the_chat(relay, owned_task, native_chat, tmp_path, monkeypatch):
    job, _, _ = owned_task
    owner = native_chat('agy', installed=True)
    args = ('agy', '--task-id', 'demo', '--board-id', 'record', '--json')
    first = relay(*args)
    assert first.returncode == 0, first.stdout + first.stderr
    monkeypatch.setenv('HW_RUN_OWNER', owner)
    result = relay('agy', '--task-id', 'demo', '--board-id', owner, '--json')
    assert result.returncode == 1, result.stdout + result.stderr
    assert 'already adopted' in json.loads(result.stdout)['error']
    assert json.loads((job / 'owner.json').read_text())['owner'] == owner
    with sqlite3.connect(tmp_path / 'board.db') as c:
        assert c.execute('SELECT id,owner FROM entries').fetchall() == [(owner, owner)]
        assert c.execute('SELECT task,owner FROM chat_adoptions').fetchall() == [('demo', owner)]


def test_native_board_conflict_does_not_take_live_foreign_record(relay, owned_task, native_chat, tmp_path):
    job, _, board = owned_task
    owner = native_chat('codex')
    board('register', '--kind', 'codex-session', '--id', owner, '--owner', 'claude:foreign')
    result = relay('codex', '--task-id', 'demo', '--board-id', 'record', '--json')
    assert result.returncode == 1, result.stdout + result.stderr
    assert 'different owner' in json.loads(result.stdout)['error']
    assert json.loads((job / 'owner.json').read_text())['owner'] == 'claude:old'
    with sqlite3.connect(tmp_path / 'board.db') as c:
        assert c.execute('SELECT id,owner FROM entries ORDER BY id').fetchall() == [
            (owner, 'claude:foreign'), ('record', 'claude:old')]
        assert c.execute('SELECT owner FROM chat_adoptions').fetchall() == []


def test_model_priority_uses_same_checkout_then_defaults(relay, tmp_path, monkeypatch):
    root = tmp_path / 'release'
    (root / 'bin').mkdir(parents=True)
    shutil.copy2(ROOT / 'bin/horcachat', root / 'bin/horcachat')
    defaults = Path('tools/hw-run/wrap/horcachat_defaults.json')
    (root / defaults.parent).mkdir(parents=True)
    for name in ('hw_run_view.py', 'hw_run_adoption.py'):
        shutil.copy2(ROOT / defaults.parent / name, root / defaults.parent / name)
    profiles = json.loads((ROOT / defaults).read_text())
    profiles['claude']['model'] = 'fallback-claude'
    (root / defaults).write_text(json.dumps(profiles))
    symlink = tmp_path / 'installed-horcachat'
    symlink.symlink_to(root / 'bin/horcachat')
    registry = root / 'models.yaml'
    registry.write_text('''models:
  yaml-claude:
    runtimes: [claude]
families:
  opus:
    latest: 'yaml-claude' # checked into the release
''')
    discovered = tmp_path / 'custom-discovery.json'
    monkeypatch.setenv('HW_MODELS_DISCOVERED', str(discovered))
    discovered.write_text(json.dumps({'families': {'claude-opus': {
        'claude': {'latest': 'discovered-claude'}, 'agy': {'latest': 'other-cli'},
    }}}))

    def model():
        result = subprocess.run([str(symlink), 'claude', '--dry-run', '--json'], cwd=tmp_path,
                                text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)['model']

    assert model() == 'discovered-claude'
    monkeypatch.delenv('HW_MODELS_DISCOVERED')
    state_file = tmp_path / 'state/hw-run/models_discovered.json'
    state_file.parent.mkdir(parents=True)
    state_file.write_bytes(discovered.read_bytes())
    assert model() == 'discovered-claude'
    state_file.write_text('{"families": {"claude-opus": {"agy": {"latest": "wrong-cli"}}}}')
    assert model() == 'yaml-claude'
    state_file.write_text('invalid JSON')
    assert model() == 'yaml-claude'
    registry.write_text(registry.read_text().replace('runtimes: [claude]', 'runtimes: [agy]'))
    assert model() == 'fallback-claude'
    registry.unlink()
    assert model() == 'fallback-claude'


def test_shared_horcachat_skill_describes_handoff():
    skill = (ROOT / 'skills/own/horcachat/SKILL.md').read_text(encoding='utf-8')
    assert len(skill.splitlines()) <= 120
    assert 'name: horcachat' in skill and '~/.agents/skills/handoff/SKILL.md' in skill


def test_close_watcher_waits_for_stable_idle_and_preserves_neighbors():
    """Exercise the actual one-shot logic with a fake clock and no Orca client."""
    import ast
    tree = ast.parse((ROOT / 'bin/horcachat').read_text())
    script = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                  and any(getattr(t, 'id', '') == 'CLOSE_WATCHER' for t in n.targets))
    body = script[script.index('async function retire('):script.index('async function main(')]
    program = 'const delay = async () => {};\n' + body + r"""
import assert from "node:assert/strict"
async function check(scenario, expected) {
  let polls = 0
  const closed = []
  const source = {orcaSessionId:"src", hostId:"local", kind:"chat", state:"done", worktreeId:"w", updatedAt:7}
  const sibling = {...source, orcaSessionId:"neighbor"}
  const target = {...source, orcaSessionId:"dst", state:"working"}
  const api = {async call(method, params) {
    if (method === "agentSession.close") {
      assert.equal(polls, 3)
      closed.push(params.sessionId)
      return {result:{ok:true}}
    }
    assert.equal(method, "agent.list")
    polls++
    const caller = {...source}
    if (polls === 1 || scenario === "timeout") caller.state = "working"
    if (polls === 3 && scenario === "changed") caller.updatedAt++
    if (polls === 3 && scenario === "resumed") caller.state = "working"
    if (scenario === "approval") caller.state = "waiting"
    if (scenario === "foreign") caller.hostId = "remote"
    const agents = [sibling]
    if (scenario !== "lost") agents.push(polls < 3 && scenario === "slow" ? {...target, state:"starting"} : target)
    if (!closed.length || scenario === "not_closed") agents.push(caller)
    return {result:{agents, truncated:false}}
  }}
  assert.equal(await retire(api,"src","dst","w"), expected)
  assert.deepEqual(closed, ["closed","still_open"].includes(expected) ? ["src"] : [])
}
await check("normal", "closed")
await check("slow", "closed")
await check("changed", "source_changed")
await check("resumed", "source_not_idle")
await check("approval", "source_not_idle")
await check("foreign", "identity_changed")
await check("lost", "identity_changed")
await check("timeout", "timeout")
await check("not_closed", "still_open")
"""
    subprocess.run(['node', '--input-type=module'], input=program, text=True, check=True, timeout=15)


@pytest.mark.parametrize('case', ['local', 'worker', 'nested', 'ambiguous', 'remote', 'failure', 'untrusted'])
def test_sender_lease_and_one_shot_start(case, tmp_path, monkeypatch):
    import runpy
    monkeypatch.setattr(sys, 'path', list(sys.path))
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    schedule = runpy.run_path(str(ROOT / 'bin/horcachat'))['schedule_source_close']
    import hw_run_adoption as adoption
    from hw_run_view import SHELL_SESSION_VARS
    for key in ['TMPDIR', 'HW_RUN_JOB_ID', 'HW_RUN_CONFINEMENT', 'ORCA_REMOTE_PAIRING',
                'ORCA_PAIRING_CODE', *(name for name, _ in SHELL_SESSION_VARS)]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('ORCA_ENVIRONMENT', 'remote' if case == 'remote' else 'local')
    monkeypatch.setenv('ORCA_AGENT_SESSION_ID', 'src')
    monkeypatch.setenv('CODEX_THREAD_ID', 'nested' if case == 'nested' else 'native')
    monkeypatch.setenv('HOME', str(tmp_path))
    if case == 'worker':
        monkeypatch.setenv('HW_RUN_JOB_ID', 'worker')
    sdk = tmp_path / '.local/share/orca/sdk'
    for f in ('node_modules/esbuild/bin/esbuild', 'src/cli/runtime/client.ts'):
        (sdk / f).parent.mkdir(parents=True)
        (sdk / f).write_text('fixture')
    if case == 'untrusted':
        sdk.chmod(0o777)
    monkeypatch.setattr(adoption, 'profile_path', lambda: tmp_path)
    monkeypatch.setattr(adoption, '_ancestors', lambda: {11: 42})
    leases = [adoption.Identity('src', 'w', 'codex:native', 11, 42)]
    if case == 'ambiguous':
        leases.append(adoption.Identity('other', 'w', 'agy:other', 11, 42))
    monkeypatch.setattr(adoption, 'identities', lambda profile, for_delivery: leases)
    calls = []

    def fake_run(args, **kw):
        calls.append(args[0])
        if len(calls) == 1:
            Path(args[-1].split('=', 1)[1]).write_text('bundle')
            return
        assert args[0] == '/usr/bin/systemd-run'
        assert args[-3:] == ['src', 'dst', 'w']
        if case == 'failure':
            raise OSError()
        script = Path(args[-5])
        script.unlink()
        script.parent.rmdir()

    monkeypatch.setattr(subprocess, 'run', fake_run)
    import shutil
    monkeypatch.setattr(shutil, 'which', lambda name: '/fake/node')
    result = schedule('orca', 'src', 'dst', 'w')
    assert result['status'] == {'local': 'scheduled', 'failure': 'failed',
                                'untrusted': 'failed'}.get(case, 'skipped')
    assert len(calls) == (2 if case in ('local', 'failure') else 0)
    assert not list((tmp_path / '.cache/tmp').glob('horcachat-*'))
