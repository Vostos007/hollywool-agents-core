"""Offline contracts for the stacked Companion thread-unload package."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'tools/codex-companion-thread-unload'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_manifest_and_patch_hashes():
    manifest = json.loads((PACKAGE / 'manifest.json').read_text())
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    idle = ROOT / 'tools/codex-companion-idle-recycle/manifest.json'
    assert manifest['stacked_on']['manifest_sha256'] == digest(idle)
    assert manifest['patch']['sha256'] == digest(PACKAGE / manifest['patch']['file'])
    name = 'plugins/codex/scripts/lib/app-server.mjs'
    assert manifest['files'][name]['before'] == json.loads(idle.read_text())['files'][name]['after']


def test_descendants_cycles_and_orphans():
    check = load('check_drain', PACKAGE / 'check_drain.py')
    assert check.descendants(1, [(2, 1), (3, 2), (4, 1), (8, 9), (1, 3), (10, 11)]) == {2, 3, 4}
    assert check.descendants(22, [(2, 1)]) == set()


def test_process_identities_from_stat(tmp_path, monkeypatch):
    check = load('check_process_table', PACKAGE / 'check_drain.py')
    for pid, parent, start, state in [(2, 1, 100, 'S'), (3, 2, 200, 'S'), (4, 1, 300, 'Z')]:
        directory = tmp_path / str(pid)
        directory.mkdir()
        fields = [state, str(parent)] + ['0'] * 17 + [str(start)]
        (directory / 'stat').write_text(f'{pid} (name with ) space) ' + ' '.join(fields))
    monkeypatch.setattr(check, 'Path', lambda path: tmp_path)
    assert check.descendant_identities(1, check.process_table()) == {(2, 100), (3, 200)}


@pytest.mark.parametrize(('current', 'broker_alive', 'expected'), [
    ({(2, 100), (3, 200)}, True, 'ok'),
    ({(2, 100), (3, 200), (4, 300)}, True, 'wait'),
    (set(), True, 'failed'),
    ({(2, 100), (3, 200)}, False, 'failed'),
    ({(2, 101), (3, 200)}, True, 'failed'),
    ({(4, 100), (3, 200)}, True, 'failed'),
])
def test_check_settled(current, broker_alive, expected):
    check = load('check_settled', PACKAGE / 'check_drain.py')
    state, reason = check.check_settled({(2, 100), (3, 200)}, current, broker_alive)
    assert state == expected
    assert bool(reason) == (expected == 'failed')


def test_arguments():
    check = load('check_args', PACKAGE / 'check_drain.py')
    args = check.parse_args(['--plugin', 'plugin', '--tasks', '3', '--settle', '2'])
    assert (args.plugin, args.tasks, args.settle) == (Path('plugin'), 3, 2)
    with pytest.raises(SystemExit):
        check.parse_args(['--plugin', 'plugin', '--tasks', '0'])
    with pytest.raises(SystemExit):
        check.parse_args(['--plugin', 'plugin', '--settle', '-1'])
