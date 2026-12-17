"""hw-chat model: смена модели открытого чата Orca на месте, через публичный CLI с поддельной Orca."""
import json
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SID = '00000000-0000-4000-8000-000000000001'

FAKE = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
log = Path(os.environ['FAKE_LOG'])
with log.open('a') as handle:
    handle.write(json.dumps(sys.argv[1:]) + '\n')
cmd = sys.argv[1:3]
if cmd == ['agent', 'show']:
    agent = os.environ.get('FAKE_AGENT', 'claude')
    kind = os.environ.get('FAKE_KIND', 'chat')
    places = [] if agent == 'none' else [{'agent': agent, 'kind': kind}]
    print(json.dumps({'ok': True, 'result': {'places': places}}))
elif cmd == ['agent', 'models']:
    if os.environ.get('FAKE_MODELS_EMPTY'):
        print('{}')
        sys.exit(0)
    print(json.dumps({'ok': True, 'result': {'models': [{'id': 'claude-sonnet-5-5'}, {'id': 'haiku'}]}}))
elif cmd == ['agent', 'send']:
    if os.environ.get('FAKE_SEND_EMPTY'):
        print('{}')
        sys.exit(0)
    if 'FAKE_SEND_STATUS' in os.environ:
        print(json.dumps({'ok': True, 'result': {'status': os.environ['FAKE_SEND_STATUS'],
                                                  'receipt': {'requestId': 'req-x'}}}))
        sys.exit(0)
    if os.environ.get('FAKE_SEND_NO_ID'):
        print(json.dumps({'ok': True, 'result': {'status': 'accepted', 'receipt': {}}}))
        sys.exit(0)
    if os.environ.get('FAKE_SEND_FAIL'):
        print(json.dumps({'ok': False, 'error': {'code': 'chat_closed'}}))
        sys.exit(1)
    n = sum(1 for line in log.read_text().splitlines() if '"send"' in line)
    print(json.dumps({'ok': True, 'result': {'status': 'accepted', 'receipt': {'requestId': f'req-{n}'}}}))
else:
    sys.exit(99)
'''


@pytest.fixture
def chat(tmp_path, monkeypatch):
    orca = tmp_path / 'orca'
    orca.write_text(FAKE)
    orca.chmod(0o755)
    log = tmp_path / 'log.jsonl'
    monkeypatch.setenv('ORCA_CLI_COMMAND', str(orca))
    monkeypatch.setenv('FAKE_LOG', str(log))
    for key in ('FAKE_AGENT', 'FAKE_KIND', 'FAKE_SEND_FAIL', 'FAKE_SEND_EMPTY', 'FAKE_MODELS_EMPTY',
                'FAKE_SEND_NO_ID', 'FAKE_SEND_STATUS'):
        monkeypatch.delenv(key, raising=False)

    def run(*args):
        result = subprocess.run([str(ROOT / 'bin/hw-chat'), *args, '--json'], text=True,
                                capture_output=True, timeout=30, env=dict(os.environ))
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result, (json.loads(result.stdout) if result.stdout.strip() else None), calls

    return run


def sends(calls):
    return [call[3] for call in calls if call[:2] == ['agent', 'send']]


def test_claude_chat_gets_model_and_effort_in_place(chat):
    result, out, calls = chat('model', SID, '--model', 'claude-sonnet-5-5', '--effort', 'high')
    assert result.returncode == 0, result.stdout + result.stderr
    assert out['ok'] is True and out['agent'] == 'claude'
    assert sends(calls) == ['/model claude-sonnet-5-5', '/effort high']
    assert [s['state'] for s in out['steps']] == ['queued', 'queued']
    assert out['check'] == f'orca agent read {SID}'
    assert not any(call[:2] in (['agent', 'launch'], ['agent', 'wait']) for call in calls)


def test_wait_flag_is_gone(chat):
    """Ревью #828: подтверждение без id сообщений не отличить от чужого — --wait снят."""
    result, _, calls = chat('model', SID, '--model', 'haiku', '--wait')
    assert result.returncode == 2 and sends(calls) == []


@pytest.mark.parametrize('agent', ['codex', 'antigravity', 'opencode'])
def test_other_agents_are_refused_without_sending(chat, monkeypatch, agent):
    monkeypatch.setenv('FAKE_AGENT', agent)
    result, out, calls = chat('model', SID, '--model', 'gpt-6.1-terra')
    assert result.returncode == 4
    assert out['error'] == 'in_place_unsupported' and 'окне чата' in out['hint']
    assert sends(calls) == []


@pytest.mark.parametrize(('args', 'error'), [
    (('not-a-session', '--model', 'haiku'), 'bad_session_id'),
    ((SID, '--model', 'haiku\n/clear'), 'bad_model_id'),
    ((SID, '--model', 'haiku please; /clear'), 'bad_model_id'),
    ((SID, '--model', 'claude-unknown-9'), 'unknown_model'),
])
def test_invalid_input_sends_nothing(chat, args, error):
    result, out, calls = chat('model', *args)
    assert result.returncode == 2 and out['error'] == error
    assert sends(calls) == []


def test_unknown_effort_is_rejected_by_parser(chat):
    result, _, calls = chat('model', SID, '--model', 'haiku', '--effort', 'turbo')
    assert result.returncode == 2 and sends(calls) == []


@pytest.mark.parametrize(('env', 'error'), [({'FAKE_KIND': 'terminal'}, 'not_a_chat'),
                                            ({'FAKE_AGENT': 'none'}, 'session_not_found')])
def test_non_chat_places_are_refused(chat, monkeypatch, env, error):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    result, out, calls = chat('model', SID, '--model', 'haiku')
    assert result.returncode == 1 and out['error'] == error and sends(calls) == []


@pytest.mark.parametrize('env', ['FAKE_SEND_FAIL', 'FAKE_SEND_NO_ID', 'FAKE_SEND_EMPTY'])
def test_failed_model_send_skips_effort(chat, monkeypatch, env):
    monkeypatch.setenv(env, '1')
    result, out, calls = chat('model', SID, '--model', 'haiku', '--effort', 'low')
    assert result.returncode == 1 and out['ok'] is False
    assert sends(calls) == ['/model haiku']
    if env == 'FAKE_SEND_NO_ID':
        assert out['steps'][0]['error'] == 'no_request_id'


def test_models_without_result_is_a_failure(chat, monkeypatch):
    monkeypatch.setenv('FAKE_MODELS_EMPTY', '1')
    result, out, calls = chat('model', SID, '--model', 'haiku')
    assert result.returncode == 1 and out['ok'] is False and sends(calls) == []


@pytest.mark.parametrize('status', ['rejected', 'not-delivered', ''])
def test_send_with_request_id_but_not_accepted_is_a_failure(chat, monkeypatch, status):
    """Долг ревью #828: квитанция ok:true с requestId, но без статуса accepted — не «queued»."""
    monkeypatch.setenv('FAKE_SEND_STATUS', status)
    result, out, calls = chat('model', SID, '--model', 'haiku', '--effort', 'low')
    assert result.returncode == 1 and out['ok'] is False
    assert out['steps'][0]['error'] == f'not_accepted: {status}'
    assert sends(calls) == ['/model haiku']
