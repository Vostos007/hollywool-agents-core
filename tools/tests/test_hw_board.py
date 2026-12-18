"""Exercise the public board CLI and simulated shell events, never real sessions."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
BOARD = ROOT / 'bin' / 'hw-board'


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('HW_BOARD_DB', str(tmp_path / 'board' / 'board.db'))
    monkeypatch.setenv('HW_RUN_JOBS', str(tmp_path / 'jobs'))
    class Environment(dict):
        def __repr__(self):
            return '<isolated test environment>'
    return Environment(os.environ)


def call(env, *args):
    assert BOARD.exists(), 'hw-board entry point is missing'
    return subprocess.run([str(BOARD), *args], env=env, cwd=ROOT,
                          capture_output=True, text=True, timeout=15)


def register(env, id, *extra):
    p = call(env, 'register', '--kind', 'claude-session', '--id', id,
             '--repo', 'demo', '--owner', 'coordinator', '--task', 'T1', *extra)
    assert p.returncode == 0, p.stdout + p.stderr


def db(env):
    return sqlite3.connect(env['HW_BOARD_DB'])


def test_leaks_reports_dead_starting_runner(env):
    job = Path(env['HW_RUN_JOBS']) / 'job-test'
    job.mkdir(parents=True)
    p = subprocess.Popen(['true'])
    p.wait()
    (job / 'status.json').write_text(json.dumps({'state': 'starting', 'runner_pid': p.pid}))
    result = call(env, 'leaks')
    assert result.returncode == 0 and 'orphan-job job-test' in result.stdout


def test_readonly_empty_board_does_not_create_db(env):
    for command in ('ls', 'leaks'):
        p = call(env, command)
        assert p.returncode == 0
    assert not Path(env['HW_BOARD_DB']).exists()


def test_register_heartbeat_close_and_owner_fence(env):
    register(env, 's1', '--branch', 'topic')
    with db(env) as c:
        c.execute('UPDATE entries SET heartbeat=?', (time.time() - 100,))
    assert call(env, 'heartbeat', 's1', '--owner', 'other').returncode == 2
    assert call(env, 'heartbeat', 's1', '--owner', 'coordinator').returncode == 0
    with db(env) as c:
        assert c.execute('SELECT heartbeat FROM entries').fetchone()[0] > time.time() - 10
    assert 's1' in call(env, 'ls', '--repo', 'demo').stdout
    assert 's1' not in call(env, 'ls', '--repo', 'elsewhere').stdout
    assert call(env, 'close', 's1', '--owner', 'coordinator').returncode == 0
    assert call(env, 'close', 's1', '--owner', 'coordinator').returncode == 0
    assert call(env, 'heartbeat', 's1', '--owner', 'coordinator').returncode == 2


def test_claim_is_atomic_across_processes_and_expires(env):
    register(env, 's1')
    register(env, 's2')
    procs = [subprocess.Popen([str(BOARD), 'claim', 'demo:topic', '--owner', s],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for s in ('s1', 's2')]
    outcomes = [(p.communicate(timeout=15), p.returncode) for p in procs]
    assert sorted(rc for _, rc in outcomes) == [0, 2]
    with db(env) as c:
        winner = c.execute('SELECT owner FROM claims').fetchone()[0]
        c.execute('UPDATE entries SET heartbeat=? WHERE id=?', (time.time() - 1801, winner))
    loser = 's2' if winner == 's1' else 's1'
    assert call(env, 'claim', 'demo:topic', '--owner', loser).returncode == 0
    assert call(env, 'claim', 'demo:topic', '--owner', loser).returncode == 0
    assert call(env, 'claim', 'invalid', '--owner', loser).returncode == 2


def test_leaks_orphan_and_double_owner_no_mutation(env, tmp_path):
    register(env, 's1', '--claim', 'demo:topic')
    register(env, 's2', '--claim', 'demo:topic')
    with db(env) as c:
        c.execute('UPDATE entries SET heartbeat=? WHERE id=?', (time.time() - 1801, 's1'))
    job = Path(env['HW_RUN_JOBS']) / 'job-test'
    job.mkdir(parents=True)
    status = job / 'status.json'
    status.write_text(json.dumps({'state': 'running', 'runner_pid': 2147483647}))
    before = status.read_bytes()
    p = call(env, 'leaks')
    assert p.returncode == 0
    assert 'orphan-job job-test' in p.stdout
    assert 'stale s1' in p.stdout
    assert 'double-owner demo:topic' in p.stdout
    assert status.read_bytes() == before


def test_output_limits_redaction(env):
    fake = 'sk-' + 'abcdefgh1234567890'  # собран из кусков: сканер секретов не видит литерала
    for n in range(24):
        register(env, f's{n}', '--task', f'email=user@example.test token={fake}',
                 '--claim', 'demo:topic')
    for command, limit in (('ls', 10), ('leaks', 20)):
        p = call(env, command)
        assert p.returncode == 0
        assert len(p.stdout.splitlines()) <= limit
        assert '@example.test' not in p.stdout and 'sk-abcdefgh' not in p.stdout


def test_old_worktree_without_process_is_reported(env, tmp_path):
    spec = importlib.util.spec_from_file_location('hw_board', ROOT / 'tools' / 'hw-board' / 'hw_board.py')
    assert spec and spec.loader and Path(spec.origin).exists(), 'board implementation missing'
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tree = tmp_path / 'old-tree'
    tree.mkdir()
    (tree / '.git').write_text('gitdir: dummy')
    old = time.time() - 90000
    os.utime(tree / '.git', (old, old))
    os.utime(tree, (old, old))
    assert module.idle_worktrees([str(tree)], set(), time.time())
    assert not module.idle_worktrees([str(tree)], {str(tree / 'subdir')}, time.time())
    assert tree.exists()


def test_hook_register_pulse_and_close(env, tmp_path):
    for event in ('SessionStart', 'PostToolUse', 'SessionEnd'):
        p = hook(env, {'session_id': 'test-session', 'cwd': str(tmp_path),
                       'hook_event_name': event})
        assert p.returncode == 0 and not p.stdout
        with db(env) as c:
            row = c.execute('SELECT id,status FROM entries').fetchone()
        assert row == ('claude:test-session', 'closed' if event == 'SessionEnd' else 'running')


def test_agy_session_register_pulse_claim_close(env):
    """AGY-оркестратор — полноправная запись доски (ADR 0005)."""
    p = call(env, 'register', '--kind', 'agy-session', '--id', 'agy:conv-1', '--repo', 'demo',
             '--branch', 'topic', '--owner', 'agy:conv-1', '--task', 'T-agy', '--claim', 'demo:topic')
    assert p.returncode == 0, p.stdout + p.stderr
    assert 'agy:conv-1' in p.stdout
    with db(env) as c:
        assert c.execute('SELECT kind,owner,status FROM entries').fetchone() == (
            'agy-session', 'agy:conv-1', 'running')
    assert call(env, 'heartbeat', 'agy:conv-1', '--owner', 'agy:conv-1').returncode == 0
    assert call(env, 'claim', 'demo:other', '--owner', 'agy:conv-1').returncode == 0
    listing = call(env, 'ls', '--repo', 'demo')
    assert 'agy-session | agy:conv-1 | demo | topic | T-agy | agy:conv-1 | running |' in listing.stdout
    assert call(env, 'close', 'agy:conv-1', '--owner', 'agy:conv-1').returncode == 0
    with db(env) as c:
        assert c.execute('SELECT status FROM entries').fetchone() == ('closed',)
        assert c.execute('SELECT owner FROM claims').fetchall() == []  # close releases claims
    bad = call(env, 'register', '--kind', 'agy-session', '--id', 'bad id', '--owner', 'o')
    assert bad.returncode == 2
    unknown = call(env, 'register', '--kind', 'gemini-session', '--id', 'g:1', '--owner', 'o')
    assert unknown.returncode == 2


def hook(env, payload, **shell_env):
    """Хук с payload оболочки; переменные сессии — только те, что назвал тест."""
    env = {k: v for k, v in env.items() if k not in SESSION_VARS + ('HW_BOARD_SHELL',)}
    env.update(shell_env)
    return subprocess.run([sys.executable, str(ROOT / 'tools' / 'hw-board' / 'session_hook.py')],
                          env=env, text=True, input=json.dumps(payload), capture_output=True, timeout=10)


SESSION_VARS = ('ANTIGRAVITY_CONVERSATION_ID', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID',
                'CLAUDE_CODE_SESSION_ID')


def entries(env):
    with db(env) as c:
        return c.execute('SELECT id,kind,status,worktree FROM entries ORDER BY id').fetchall()


def test_hook_agy_session_from_payload(env, tmp_path):
    """AGY: hookEventName + conversationId; SessionStart регистрирует, остальные события
    держат пульс; рабочая папка — первый workspacePaths."""
    for event in ('SessionStart', 'PreInvocation', 'PostToolUse', 'Stop'):
        p = hook(env, {'hookEventName': event, 'conversationId': 'conv-1',
                       'workspacePaths': [str(tmp_path)]})
        assert p.returncode == 0 and p.stdout == '{}\n' and not p.stderr, p.stderr
    assert entries(env) == [('agy:conv-1', 'agy-session', 'running', str(tmp_path))]
    with db(env) as c:
        first = c.execute('SELECT heartbeat FROM entries').fetchone()[0]
    assert 0 <= time.time() - first < 10


def test_hook_agy_session_id_from_environment(env, tmp_path):
    p = hook(env, {'hookEventName': 'SessionStart', 'cwd': str(tmp_path)},
             ANTIGRAVITY_CONVERSATION_ID='conv-2')
    assert p.returncode == 0 and p.stdout == '{}\n', p.stderr
    assert entries(env) == [('agy:conv-2', 'agy-session', 'running', str(tmp_path))]


def test_hook_agy_event_from_environment(env, tmp_path):
    p = hook(env, {'cwd': str(tmp_path)}, ANTIGRAVITY_CONVERSATION_ID='conv-env',
             ORCA_ANTIGRAVITY_EVENT='SessionStart')
    assert p.returncode == 0 and p.stdout == '{}\n'
    p = hook(env, {}, ANTIGRAVITY_CONVERSATION_ID='conv-env',
             ORCA_ANTIGRAVITY_EVENT='PreInvocation')
    assert p.returncode == 0 and p.stdout == '{}\n'
    assert entries(env) == [('agy:conv-env', 'agy-session', 'running', str(tmp_path))]


def test_hook_claude_stop_ignores_inherited_agy_output(env, tmp_path):
    p = hook(env, {'hook_event_name': 'SessionStart', 'session_id': 'worker', 'cwd': str(tmp_path)})
    assert p.returncode == 0 and p.stdout == ''
    with db(env) as c:
        c.execute('UPDATE entries SET heartbeat=1')
    p = hook(env, {'hook_event_name': 'Stop', 'session_id': 'worker'}, ORCA_ANTIGRAVITY_EVENT='Stop')
    assert p.returncode == 0 and p.stdout == ''
    with db(env) as c:
        assert c.execute('SELECT id, heartbeat FROM entries').fetchone()[0] == 'claude:worker'
        assert c.execute('SELECT heartbeat FROM entries').fetchone()[0] > 1


def test_hook_nested_claude_session_with_codex_env(env, tmp_path):
    p = hook(env, {'hook_event_name': 'SessionStart', 'session_id': 'worker', 'cwd': str(tmp_path)},
             CLAUDE_CODE_SESSION_ID='worker', CODEX_THREAD_ID='outer')
    assert p.returncode == 0 and p.stdout == ''
    assert entries(env) == [('claude:worker', 'claude-session', 'running', str(tmp_path))]


def test_hook_codex_payload_session_with_codex_env(env, tmp_path):
    p = hook(env, {'hook_event_name': 'SessionStart', 'session_id': 'payload', 'cwd': str(tmp_path)},
             CODEX_THREAD_ID='thread-1')
    assert p.returncode == 0 and p.stdout == ''
    assert entries(env) == [('codex:payload', 'codex-session', 'running', str(tmp_path))]


def test_hook_codex_session_from_environment_and_shell_marker(env, tmp_path):
    """Codex: id из CODEX_THREAD_ID/CODEX_SESSION_ID; payload формата Claude относится
    к Codex только при HW_BOARD_SHELL=codex; SessionEnd закрывает."""
    p = hook(env, {'hook_event_name': 'SessionStart', 'cwd': str(tmp_path)}, CODEX_THREAD_ID='thread-1')
    assert p.returncode == 0 and not p.stdout, p.stderr
    p = hook(env, {'hook_event_name': 'SessionStart', 'session_id': 's-1', 'cwd': str(tmp_path)},
             HW_BOARD_SHELL='codex', CODEX_SESSION_ID='ignored-when-payload-has-id')
    assert p.returncode == 0 and not p.stdout, p.stderr
    p = hook(env, {'hook_event_name': 'SessionEnd', 'session_id': 's-1'}, HW_BOARD_SHELL='codex')
    assert entries(env) == [('codex:s-1', 'codex-session', 'closed', str(tmp_path)),
                            ('codex:thread-1', 'codex-session', 'running', str(tmp_path))]


def test_hook_payload_names_its_own_shell_before_inherited_variables(env, tmp_path):
    """Воркер, запущенный оркестратором AGY, наследует его переменную сессии, но его
    payload — Claude: запись воркера остаётся записью Claude."""
    p = hook(env, {'hook_event_name': 'SessionStart', 'session_id': 'worker-1', 'cwd': str(tmp_path)},
             ANTIGRAVITY_CONVERSATION_ID='orchestrator')
    assert p.returncode == 0 and not p.stdout, p.stderr
    assert entries(env) == [('claude:worker-1', 'claude-session', 'running', str(tmp_path))]
    p = hook(env, {'hook_event_name': 'SessionEnd', 'session_id': 'worker-1'},
             ANTIGRAVITY_CONVERSATION_ID='orchestrator')
    assert entries(env) == [('claude:worker-1', 'claude-session', 'closed', str(tmp_path))]


def test_hook_without_a_session_touches_nothing(env):
    for payload in ({'hook_event_name': 'PostToolUse'}, {'hookEventName': 'Stop'},
                    {'conversationId': 'bad/id!'}, {'session_id': ''}):
        p = hook(env, payload)
        expected = '{}\n' if 'hookEventName' in payload or 'conversationId' in payload else ''
        assert p.returncode == 0 and p.stdout == expected, p.stderr + repr(payload)
    assert not Path(env['HW_BOARD_DB']).exists()


def test_symlink_db_is_refused_without_touching_target(env, tmp_path):
    other = tmp_path / 'other'
    other.write_text('untouched')
    target = Path(env['HW_BOARD_DB'])
    target.parent.mkdir()
    target.symlink_to(other)
    assert call(env, 'register', '--kind', 'claude-session', '--id', 's1', '--owner', 'me').returncode == 2
    assert other.read_text() == 'untouched'


def test_owner_search_live_records_and_exit_codes(env):
    """owner: слово → живой держатель по заявкам/task/ветке; 0 найдено, 1 нет."""
    p = call(env, 'register', '--kind', 'claude-session', '--id', 'claude:me', '--repo', 'demo',
             '--branch', 'claude/kits-demo', '--task', 'подбор наборов',
             '--owner', 'claude:me')
    assert p.returncode == 0, p.stdout + p.stderr
    assert call(env, 'claim', 'demo:kits', '--owner', 'claude:me').returncode == 0
    p = call(env, 'owner', 'kits')
    assert p.returncode == 0, p.stdout + p.stderr
    lines = p.stdout.splitlines()
    assert lines[0] == 'repo | owner | branch | claims'
    row = next(line for line in lines if 'claude:me' in line)
    assert 'claude/kits-demo' in row and 'demo:kits' in row
    # слово из task находится той же записью
    assert call(env, 'owner', 'набор').returncode == 0
    # нет такого слова — код 1, без создания базы при её отсутствии
    assert call(env, 'owner', 'zzz').returncode == 1
    assert call(env, 'owner', 'kits', '--repo', 'elsewhere').returncode == 1
    # протухшая запись владельцем не считается
    with db(env) as c:
        c.execute('UPDATE entries SET heartbeat=?', (time.time() - 1801,))
    assert call(env, 'owner', 'kits').returncode == 1
    # пустое слово — отказ, не поиск
    assert call(env, 'owner', '').returncode == 2


def test_owner_search_limits_output(env):
    for n in range(15):
        register(env, f's{n}', '--branch', f'topic-{n}', '--claim', 'demo:topic')
    p = call(env, 'owner', 'topic')
    assert p.returncode == 0
    assert len(p.stdout.splitlines()) <= 10


def test_owner_search_shows_record_id_when_owner_differs(env):
    """Ревью PR #796, п.10: запись зарегистрировал координатор — owner показывает
    и владельца записи, и id сессии, за которой числится заявка."""
    p = call(env, 'register', '--kind', 'claude-session', '--id', 'claude:example', '--repo', 'demo',
             '--branch', 'claude/kits-demo', '--owner', 'coordinator:example')
    assert p.returncode == 0, p.stdout + p.stderr
    assert call(env, 'claim', 'demo:kits', '--owner', 'claude:example').returncode == 0
    p = call(env, 'owner', 'kits')
    assert p.returncode == 0, p.stdout + p.stderr
    row = next(line for line in p.stdout.splitlines() if 'example' in line)
    assert 'coordinator:example' in row  # владелец записи
    assert 'claude:example' in row       # id записи, за которой числится заявка
    # обычный случай (id == owner) формат не меняет
    p = call(env, 'register', '--kind', 'claude-session', '--id', 'claude:me2', '--repo', 'demo2',
             '--branch', 'topic-x', '--owner', 'claude:me2')
    assert p.returncode == 0, p.stdout + p.stderr
    p = call(env, 'owner', 'topic-x')
    row = next(line for line in p.stdout.splitlines() if 'claude:me2' in line)
    assert row == 'demo2 | claude:me2 | topic-x | -'
