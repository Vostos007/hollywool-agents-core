import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / 'hooks' / 'orchestrator_role_guard.py'


def run(tmp_path, payload, role='coordinator'):
    env = {**os.environ, 'HOME': str(tmp_path), 'HW_PRODUCT_ROOTS': str(tmp_path / 'product'), 'HW_ROLE': role}
    return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env)


@pytest.mark.parametrize('shape', ['claude', 'codex', 'agy-edit', 'agy-write'])
def test_product_edit_warns(tmp_path, shape):
    path = str(tmp_path / 'product' / 'src' / 'a.py')
    payload = {'claude': {'tool_name': 'Edit', 'tool_input': {'file_path': path}},
               'codex': {'tool_name': 'apply_patch', 'tool_input': {'patch': f'*** Update File: {path}\n'}},
               'agy-edit': {'toolCall': {'name': 'edit_file', 'args': {'TargetFile': path}}},
               'agy-write': {'toolCall': {'name': 'write_file', 'args': {'Path': path}}}}[shape]
    p = run(tmp_path, payload)
    assert p.returncode == 0 and not p.stderr
    data = json.loads(p.stdout)
    if shape.startswith('agy'):
        assert data['decision'] == 'allow' and data['reason']
    elif shape == 'codex':
        assert data['systemMessage']
    else:
        assert data['hookSpecificOutput']['additionalContext']


@pytest.mark.parametrize('path', ['SPEC.md', 'CONTEXT.md', 'GLOSSARY.md', 'BRIEF-1.md', '.ask/q', 'docs/adr/a.md', 'docs/grill/a.md', '.scratch/a'])
def test_governance_exempt(tmp_path, path):
    p = run(tmp_path, {'tool_name': 'Write', 'tool_input': {'file_path': str(tmp_path / 'product' / path)}})
    assert p.returncode == 0 and not p.stderr


@pytest.mark.parametrize('field', ['command', 'input', 'patch'])
def test_apply_patch_fields_warn(tmp_path, field):
    path = tmp_path / 'product' / 'src' / 'a.py'
    p = run(tmp_path, {'tool_name': 'apply_patch', 'tool_input': {field: f'*** Update File: {path}\n'}})
    assert json.loads(p.stdout)['systemMessage']


def test_delete_patch_warns(tmp_path):
    path = tmp_path / 'product' / 'src' / 'a.py'
    p = run(tmp_path, {'tool_name': 'apply_patch', 'tool_input': {'patch': f'*** Delete File: {path}\n'}})
    assert json.loads(p.stdout)['systemMessage']


@pytest.mark.parametrize('marker', [{'agent': {'id': 'child'}}, {'subagent': {'id': 'child'}},
                                    {'tool_input': {'agent_id': 'child'}},
                                    {'tool_input': {'agent': {'id': 'child'}}}])
def test_nested_subagent_exempt(tmp_path, marker):
    payload = {'tool_name': 'Write', **marker}
    payload['tool_input'] = {**payload.get('tool_input', {}), 'path': str(tmp_path / 'product' / 'x')}
    assert not run(tmp_path, payload).stdout


@pytest.mark.parametrize('key', ['agent_id', 'agentId', 'parentConversationId', 'parent_conversation_id'])
@pytest.mark.parametrize('location', ['top', 'args', 'tool_input'])
def test_subagent_markers_across_payload(tmp_path, key, location):
    payload = {'toolCall': {'name': 'write_file', 'args': {'Path': str(tmp_path / 'product' / 'x')}}}
    target = payload if location == 'top' else payload['toolCall']['args'] if location == 'args' else payload.setdefault('tool_input', {})
    target[key] = 'child'
    assert json.loads(run(tmp_path, payload).stdout) == {'decision': 'allow'}


@pytest.mark.parametrize('key', ['agent', 'subagent'])
def test_agy_nested_agent_marker_exempt(tmp_path, key):
    payload = {'toolCall': {'name': 'write_file', 'args': {'Path': str(tmp_path / 'product' / 'x'), key: {'id': 'child'}}}}
    assert json.loads(run(tmp_path, payload).stdout) == {'decision': 'allow'}


def test_non_coordinator_exempt(tmp_path):
    p = run(tmp_path, {'tool_name': 'Write', 'tool_input': {'path': str(tmp_path / 'product' / 'x')}}, role='worker')
    assert not p.stdout and not p.stderr


def test_subagent_exempt(tmp_path):
    p = run(tmp_path, {'agent_id': 'child', 'tool_name': 'Write', 'tool_input': {'path': str(tmp_path / 'product' / 'x')}})
    assert p.returncode == 0 and not p.stderr
