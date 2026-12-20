"""Private board integration with limits and the worker runtime."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from test_hw_board import ROOT, call, db, env  # noqa: F401


def test_reused_pids_are_not_live_in_limits_or_board(env):
    sys.path.insert(0, str(ROOT / 'tools' / 'hw-run'))
    import limits
    pid = os.getpid()
    ticks = int(Path(f'/proc/{pid}/stat').read_bytes().rpartition(b')')[2].split()[19])
    root = Path(env['HW_RUN_JOBS'])
    for state in ('starting', 'running'):
        job = root / ('job-' + state)
        job.mkdir(parents=True)
        (job / 'status.json').write_text(json.dumps({
            'state': state, 'runner_pid': pid, 'runner_start': ticks + 1,
            'pid': pid, 'pid_start': ticks + 1, 'agent': 'sonnet',
        }))
        (job / 'request.json').write_text(json.dumps({'agent': 'sonnet'}))
    assert limits.running_jobs(root) == []
    result = call(env, 'leaks')
    assert result.returncode == 0
    assert 'orphan-job job-starting' in result.stdout
    assert 'orphan-job job-running' in result.stdout


@pytest.fixture
def board_worker(env, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'tools' / 'hw-run'))
    import hw_run

    roster = tmp_path / 'roster.yaml'
    roster.write_text(json.dumps({'models': [{'id': 'fake', 'can': ['worker'], 'hw_run': {
        'cli': 'pi', 'provider': 'openai-codex', 'quota': 'codex',
        'default_model': 'demo-board', 'models': {'demo-board': {}}}}]}))
    models = tmp_path / 'models.yaml'
    models.write_text(json.dumps({'models': {'demo-board': {'runtimes': ['pi']}}}))
    monkeypatch.setenv('HW_RUN_ROSTER', str(roster))
    monkeypatch.setenv('HW_MODEL_REGISTRY', str(models))
    monkeypatch.setenv('HW_RUN_MODELS_DISCOVERED', str(tmp_path / 'no-discovery.json'))
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(tmp_path / 'limits.json'))
    monkeypatch.setenv('HW_RUN_PI_ONESHOT', '1')
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setattr(hw_run, 'REPO_ROOT', tmp_path)  # quota marks stay in the fixture
    return hw_run


@pytest.mark.parametrize('reason,used,should_mark', [
    ('ok', 100, False), ('limit', 100, True), ('timeout', 100, False),
    ('limit', None, False), ('limit', 95, False),
])
def test_hw_run_writes_start_and_finish(env, board_worker, tmp_path, monkeypatch, reason, used, should_mark):
    from datetime import datetime, timezone

    hw_run = board_worker
    now = int(time.time())
    reset = (now + 3600) * 1000
    started = []

    def read_quota():
        usage = used if started else 30  # admission sees headroom; auto-mark needs fresh evidence
        if usage is None:
            return {'ok': False}
        return {'ok': True, 'result': {'rateLimits': {'codex': {
            'status': 'ok', 'updatedAt': now * 1000,
            'weekly': {'usedPercent': usage, 'resetsAt': reset}}}}}

    monkeypatch.setattr(hw_run.live_limits, '_read_orca', read_quota)
    binary = tmp_path / 'pi'
    if reason == 'limit':
        script = 'import sys\nsys.exit("429 weekly usage limit reached")\n'
    else:
        events = [{'type': 'message_end', 'message': {'role': 'assistant', 'model': 'demo-board',
                   'content': [{'type': 'text', 'text': 'done'}]}}, {'type': 'agent_end'}]
        script = ''.join(f'print({json.dumps(event)!r})\n' for event in events)
    binary.write_text(f'#!{sys.executable}\n{script}')
    binary.chmod(0o700)
    monkeypatch.setenv('PATH', f'{tmp_path}{os.pathsep}{os.environ["PATH"]}')
    work = tmp_path / 'work'
    subprocess.run(['git', 'init', '-q', '-b', 'feature', str(work)], check=True, capture_output=True)

    def supervise(proc, *args, **kwargs):
        with db(env) as c:
            started.extend(c.execute('SELECT kind,status,owner FROM entries').fetchall())
        proc.wait(timeout=5)
        return ('timeout' if reason == 'timeout' else None), None

    monkeypatch.setattr(hw_run, '_supervise', supervise)
    result = hw_run.run_task('fake', 'task', workdir=work, task_mode='implementation', owner='pi:tester')
    assert (result['status'], result['reason']) == (('ok', None) if reason == 'ok' else ('failed', reason))
    assert started == [('hw-run-job', 'running', 'pi:tester')]
    with db(env) as c:
        assert c.execute('SELECT id,status FROM entries').fetchall() == [(result['job_id'], 'closed')]
        assert c.execute('SELECT repo,branch,worktree FROM entries').fetchone() == (str(work), 'feature', str(work))
    marked = tmp_path / 'orchestration' / 'state' / 'worker_limits.json'
    if should_mark:
        assert json.loads(marked.read_text())['fake']['until'] == datetime.fromtimestamp(reset / 1000, timezone.utc).isoformat()
    else:
        assert not marked.exists()


def test_hw_run_unknown_agent_never_registers_a_job(env, board_worker, tmp_path, monkeypatch):
    hw_run = board_worker
    monkeypatch.setattr(hw_run.subprocess, 'Popen', lambda *a, **kw: pytest.fail('unexpected process launch'))
    with pytest.raises(hw_run.HwRunError, match='^roster: unknown agent$'):
        hw_run.run_task('not-listed', 'task', workdir=tmp_path, task_mode='implementation', owner='pi:tester')
    assert not Path(env['HW_RUN_JOBS']).exists()
    assert not Path(env['HW_BOARD_DB']).exists()
