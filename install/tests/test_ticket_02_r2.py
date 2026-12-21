import json
from pathlib import Path

import pytest
import register_hook as rh


def _put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def test_foreign_command_survives_merge_and_restore(tmp_path):
    path = tmp_path / '.claude/settings.json'
    foreign = {'type': 'command', 'command': 'echo foo no_hidden_agents.py'}
    _put(path, {'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [foreign]}]}})
    assert rh.merge(tmp_path)['ok']
    assert foreign in json.loads(path.read_text())['hooks']['PreToolUse'][0]['hooks']
    assert rh.restore(tmp_path)['ok']
    assert foreign in json.loads(path.read_text())['hooks']['PreToolUse'][0]['hooks']


def test_bad_codex_structure_prevents_all_writes(tmp_path):
    claude = tmp_path / '.claude/settings.json'
    codex = tmp_path / '.codex/hooks.json'
    _put(claude, {'existing': True})
    _put(codex, {'hooks': {'PreToolUse': {}}})
    before = claude.read_bytes(), codex.read_bytes()
    assert not rh.merge(tmp_path)['ok']
    assert (claude.read_bytes(), codex.read_bytes()) == before
    assert not (tmp_path / '.gemini/config/hooks.json').exists()


def test_restore_rejects_malformed_agy_guards_without_writes(tmp_path):
    claude = tmp_path / '.claude/settings.json'
    agy = tmp_path / '.gemini/config/hooks.json'
    _put(claude, {'existing': True})
    _put(agy, {'hollywool-guards': ['foreign']})
    before = claude.read_bytes(), agy.read_bytes()
    assert not rh.restore(tmp_path)['ok']
    assert (claude.read_bytes(), agy.read_bytes()) == before


@pytest.mark.parametrize('relative,key,event,entries', [
    ('.claude/settings.json', 'hooks', 'PreToolUse', [1]),
    ('.claude/settings.json', 'hooks', 'PreToolUse', [{}]),
    ('.codex/hooks.json', 'hooks', 'PreToolUse', [{}]),
    ('.gemini/config/hooks.json', 'hollywool-guards', 'PreToolUse', [{}]),
    ('.gemini/config/hooks.json', 'hollywool-guards', 'Other', [1]),
    ('.codex/hooks.json', 'hooks', 'PreToolUse', [{'hooks': [1]}]),
    ('.gemini/config/hooks.json', 'hollywool-guards', 'SessionStart', [1]),
    ('.gemini/config/hooks.json', 'hollywool-guards', 'PreToolUse', [{'hooks': [1]}]),
    ('.gemini/config/hooks.json', 'hollywool-guards', 'PreToolUse', [{'hooks': {}}]),
])
def test_bad_nested_structure_prevents_merge_writes(tmp_path, relative, key, event, entries):
    claude = tmp_path / '.claude/settings.json'
    _put(claude, {'existing': True})
    path = tmp_path / relative
    _put(path, {key: {event: entries}})
    before = {p: p.read_bytes() for p in (claude, path)}
    assert not rh.merge(tmp_path)['ok']
    assert all(p.read_bytes() == content for p, content in before.items())


@pytest.mark.parametrize('guards', [{'Other': [1]}, {'Other': [{'hooks': [1]}]}, {'PreToolUse': [{}]}, {'SessionStart': [1]}, {'PreToolUse': [1]},
                                    {'PreToolUse': [{'hooks': [1]}]}, {'PreToolUse': {}}])
def test_restore_bad_nested_agy_does_not_write(tmp_path, guards):
    claude = tmp_path / '.claude/settings.json'
    agy = tmp_path / '.gemini/config/hooks.json'
    _put(claude, {'hooks': {'PreToolUse': [{'hooks': [{'command': rh.hook_command(rh.HOOK_GUARD)}]}]}})
    _put(agy, {'hollywool-guards': guards})
    before = claude.read_bytes(), agy.read_bytes()
    assert not rh.restore(tmp_path)['ok']
    assert (claude.read_bytes(), agy.read_bytes()) == before


def test_foreign_wrappers_survive_merge_and_restore(tmp_path):
    path = tmp_path / '.claude/settings.json'
    commands = ["sh -c 'echo custom' hw-hook /tmp/hooks/no_hidden_agents.py",
                'wrapper sh -c x hw-hook /x/hooks/no_hidden_agents.py',
                'wrapper python3 /x/hooks/no_hidden_agents.py',
                'python3 -c x /x/hooks/no_hidden_agents.py']
    foreign = [{'command': command} for command in commands]
    _put(path, {'hooks': {'PreToolUse': [{'hooks': foreign}]}})
    assert rh.merge(tmp_path)['ok']
    assert rh.restore(tmp_path)['ok']
    assert json.loads(path.read_text())['hooks']['PreToolUse'][0]['hooks'] == foreign


def test_codex_restricted_matchers_do_not_cover_all_tools(tmp_path):
    path = tmp_path / '.codex/hooks.json'
    files = (rh.HOOK_GUARD, rh.HOOK_DENY, rh.HOOK_GH_HINT, rh.HOOK_ROLE, rh.HOOK_OWNER)
    _put(path, {'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [
        {'command': rh.hook_command(file)} for file in files]}]}})
    assert rh.merge(tmp_path)['ok']
    groups = json.loads(path.read_text())['hooks']['PreToolUse']
    commands = [hook['command'] for group in groups if not group.get('matcher') for hook in group['hooks']]
    assert {rh.hook_file_of(command).name for command in commands} >= {file.name for file in files}


def test_agy_foreign_empty_group_survives(tmp_path):
    path = tmp_path / '.gemini/config/hooks.json'
    group = {'matcher': 'foreign', 'hooks': [], 'metadata': 'keep'}
    _put(path, {'hollywool-guards': {'PreToolUse': [group]}})
    assert rh.merge(tmp_path)['ok']
    assert group in json.loads(path.read_text())['hollywool-guards']['PreToolUse']
    assert rh.restore(tmp_path)['ok']
    assert group in json.loads(path.read_text())['hollywool-guards']['PreToolUse']


def test_codex_consolidates_and_normalizes(tmp_path):
    path = tmp_path / '.codex/hooks.json'
    files = (rh.HOOK_GUARD, rh.HOOK_DENY, rh.HOOK_GH_HINT, rh.HOOK_ROLE, rh.HOOK_OWNER)
    groups = [{'hooks': [{'type': 'wrong', 'command': rh.hook_command(f), 'timeout': 99}]} for f in files]
    empty = {'hooks': [], 'metadata': 'keep'}
    _put(path, {'hooks': {'PreToolUse': groups + [empty]}})
    assert rh.merge(tmp_path)['ok']
    result = json.loads(path.read_text())['hooks']['PreToolUse']
    expected = [{'type': 'command', 'command': rh.sh_hook_command(f) if f == rh.HOOK_DENY else rh.hook_command(f), 'timeout': 5} for f in files]
    assert result == [{'hooks': expected}, empty]
    assert rh.merge(tmp_path)['already']


def test_modified_wrapper_survives_merge_and_restore(tmp_path):
    path = tmp_path / '.claude/settings.json'
    foreign = {'command': rh.hook_command(rh.HOOK_GUARD).replace('missing.log', 'custom.log')}
    assert rh.hook_file_of(foreign['command']) == Path()
    _put(path, {'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [foreign]}]}})
    for operation in (rh.merge, rh.restore):
        assert operation(tmp_path)['ok']
        assert foreign in json.loads(path.read_text())['hooks']['PreToolUse'][0]['hooks']


@pytest.mark.parametrize('bad', ['.claude/settings.json', '.codex/hooks.json'])
def test_restore_rejects_missing_hooks_before_any_write(tmp_path, bad):
    paths = [tmp_path / p for p in ('.claude/settings.json', '.codex/hooks.json', '.gemini/config/hooks.json')]
    for path in paths:
        _put(path, {'existing': True})
    _put(tmp_path / bad, {'hooks': {'PreToolUse': [{}]}})
    before = [p.read_bytes() for p in paths]
    assert not rh.restore(tmp_path)['ok']
    assert [p.read_bytes() for p in paths] == before


@pytest.mark.parametrize('event,entries', [
    ('SessionStart', [{'command': 1}]),
    ('PreToolUse', [{'hooks': [{'command': 1}]}]),
    ('Other', [{'command': 1}]),
])
def test_bad_command_prevents_merge_and_restore_writes(tmp_path, event, entries):
    paths = [tmp_path / p for p in ('.claude/settings.json', '.codex/hooks.json', '.gemini/config/hooks.json')]
    for path in paths:
        _put(path, {'existing': True})
    _put(paths[2], {'hollywool-guards': {event: entries}})
    before = [p.read_bytes() for p in paths]
    assert rh.hook_file_of(1) == Path()
    for operation in (rh.merge, rh.restore):
        assert not operation(tmp_path)['ok']
        assert [p.read_bytes() for p in paths] == before


def test_codex_owner_hook_is_installed_and_removed(tmp_path):
    assert rh.merge(tmp_path)['ok']
    path = tmp_path / '.codex/hooks.json'
    assert 'owner_question_gate.py' in path.read_text()
    assert rh.restore(tmp_path)['ok']
    assert 'owner_question_gate.py' not in path.read_text()
