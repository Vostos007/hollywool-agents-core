import sys
import time
from pathlib import Path

import pytest

from test_hw_run_premature import REFUSAL, fake_turns, git_repo, hw_run, implementation, _pi_says, read
from test_hw_run import env, plain_env  # noqa: F401


def test_trusted_cleaner_origin(tmp_path, monkeypatch):
    (tmp_path / 'hw_run_view.py').write_text('def redact(text): return text\n')
    import importlib.util

    class VirtualFinder:
        def find_spec(self, fullname, path=None, target=None):
            if fullname == 'hw_run_view':
                return importlib.util.spec_from_file_location(fullname, tmp_path / 'hw_run_view.py')
            return None

    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, 'meta_path', [VirtualFinder(), *sys.meta_path])
    monkeypatch.delitem(sys.modules, 'hw_run_view', raising=False)
    assert Path(hw_run.hw_run_view().__file__).resolve() == hw_run.REPO_ROOT / 'tools/hw-run/wrap/hw_run_view.py'


@pytest.mark.parametrize('error_type', [FileNotFoundError, SyntaxError])
def test_missing_cleaner_cancels_retry_without_leaking(env, tmp_path, monkeypatch, capsys, error_type):
    repo = git_repo(tmp_path)
    state = tmp_path / 'turns'
    secret = 'API_TOKEN=' + 'demo'
    fake_turns(env, state, [f'echo {secret} >> tests/test_seed.txt\n' + _pi_says(REFUSAL)])
    import importlib.util

    def fail_load(*args, **kwargs):
        raise error_type('unsafe details ' + secret)

    monkeypatch.setattr(importlib.util, 'spec_from_file_location', fail_load)
    result = implementation(env, repo)
    job = Path(result['job_dir'])
    assert int(state.read_text()) == 1
    assert result['status'] == 'failed' and result['reason'] == 'cleaner_unavailable'
    message = result.get('error', '') + result.get('answer', '')
    path = hw_run.REPO_ROOT / 'tools/hw-run/wrap/hw_run_view.py'
    assert f'очиститель секретов недоступен: {path}: {error_type.__name__}; автоповтор отменён' in message
    assert read(job, 'result.json')['reason'] == 'cleaner_unavailable'
    assert read(job, 'status.json')['reason'] == 'cleaner_unavailable'
    import hw_events
    logged = [e for e in hw_events.iter_events() if e.get('job_id') == job.name]
    assert [e.get('reason') for e in logged] == ['cleaner_unavailable']  # итог без повтора — в журнале
    assert not list(job.rglob('retry_prompt.md'))
    assert secret not in str(result) and secret not in str(capsys.readouterr())
    for file in job.rglob('*'):
        if file.is_file():
            assert secret.encode() not in file.read_bytes()


@pytest.mark.parametrize('scenario', ['window', 'exhausted', 'error'])
def test_cancel_wins_every_first_attempt_finalization(env, tmp_path, monkeypatch, scenario):
    repo = git_repo(tmp_path)
    state = tmp_path / 'turns'
    fake_turns(env, state, [_pi_says(REFUSAL)])
    if scenario == 'window':
        real = hw_run._run_task_once
        def run(*args, **kwargs):
            result = real(*args, **kwargs)
            hw_run.cancel_job(Path(result['job_dir']))
            return result
        monkeypatch.setattr(hw_run, '_run_task_once', run)
    else:
        def prep(*args):
            job = next(hw_run.jobs_root().glob('job-*'))
            hw_run.cancel_job(job)
            if scenario == 'error':
                raise OSError('fictional preparation error')
            time.sleep(1.2)
            return 'retry'
        monkeypatch.setattr(hw_run, '_retry_prompt', prep)
    result = implementation(env, repo, timeout_s=1 if scenario == 'exhausted' else 30)
    assert result['reason'] == 'cancelled'
    assert int(state.read_text()) == 1
    assert read(Path(result['job_dir']), 'status.json')['state'] == 'cancelled'


def test_cancel_after_move_before_second_launch(env, tmp_path, monkeypatch):
    repo = git_repo(tmp_path)
    state = tmp_path / 'turns'
    fake_turns(env, state, [_pi_says(REFUSAL)])
    real = hw_run._run_task_once
    def run(*args, **kwargs):
        if kwargs.get('job'):
            hw_run.cancel_job(kwargs['job'])
        return real(*args, **kwargs)
    monkeypatch.setattr(hw_run, '_run_task_once', run)
    result = implementation(env, repo)
    assert result['reason'] == 'cancelled'
    assert int(state.read_text()) == 1
    import hw_events
    logged = [e for e in hw_events.iter_events() if e.get('job_id') == Path(result['job_dir']).name]
    assert [e.get('reason') for e in logged] == ['cancelled']  # Codex 30.10: отмена перед повтором — одна запись


@pytest.mark.parametrize(('scenario', 'expected'), [
    ('restored', 'self_reported_partial'), ('touch_only', 'premature_finish'),
    ('edited_child', 'self_reported_partial'),
])
def test_dirty_content_changes(env, tmp_path, scenario, expected):
    repo = git_repo(tmp_path)
    state = tmp_path / 'turns'
    if scenario == 'edited_child':
        (repo / 'newdir').mkdir()
        (repo / 'newdir/a').write_text('before')
        command = 'printf after > newdir/a'
    else:
        (repo / 'seed.txt').write_text('dirty\n')
        command = 'git checkout -- seed.txt' if scenario == 'restored' else 'touch seed.txt'
    fake_turns(env, state, [command + '\n' + _pi_says(REFUSAL)])
    result = implementation(env, repo)
    # изменение содержимого — работа (не premature); самоотказ при работе — честный
    # partial (задача 08.11), поэтому restored/edited_child теперь self_reported_partial
    assert (result['reason'] or result['status']) == expected


@pytest.mark.parametrize('answer', [
    '~~~\nБлокер: file:1\n~~~\n```\noutput\n```',
    'Блокер: file:1\n```\n',
])
def test_no_blocker_without_valid_output(answer):
    assert not hw_run._blocker_evidence(answer)
