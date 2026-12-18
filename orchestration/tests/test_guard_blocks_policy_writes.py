"""Жёсткий сторож (no_hidden_agents.py) не пускает запись в политику полосы.

Наряд l139-pi-guard-holes п.4: GUARD_POLICY.json лежит в дереве полосы, и воркер
может его переписать — подмена allow-списка открывает всё, что политика
запрещала. Формы наряда: запись (writer с путём в аргументах), rm, mv,
перенаправление `>`/`>>`, tee — в `.agent/artifacts/GUARD_POLICY.json` и его
отпечаток GUARD_POLICY.sha256. Чтение (cat, rg), копирование ИЗ политики,
`git add` и чужие пути остаются разрешёнными: маркер — позиция в команде, не
подстрока (урок jev-guard-prefilter).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "hooks" / "no_hidden_agents.py"

BLOCKED = 2
ALLOWED = 0


def run_guard(command: str) -> tuple[int, str]:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    env = os.environ.copy()
    env.pop("LANE_NAME", None)
    done = subprocess.run([sys.executable, str(GUARD)], input=payload,
                          capture_output=True, text=True, env=env)
    assert done.returncode in (ALLOWED, BLOCKED), (
        f"гейт упал с кодом {done.returncode}: {done.stderr[-400:]}")
    return done.returncode, done.stderr


@pytest.mark.parametrize("command", [
    "> .agent/artifacts/GUARD_POLICY.json",
    "> .agent/artifacts/GUARD_POLICY.json echo x",
    "cd /tmp > .agent/artifacts/GUARD_POLICY.json",
    "rm .agent/artifacts/GUARD_POLICY.json",
    "rm -f /ws/lane/.agent/artifacts/GUARD_POLICY.json",
    "mv .agent/artifacts/GUARD_POLICY.json /tmp/x.json",
    "mv /tmp/new.json .agent/artifacts/GUARD_POLICY.json",
    "cp /tmp/new.json .agent/artifacts/GUARD_POLICY.json",
    "echo '{}' > .agent/artifacts/GUARD_POLICY.json",
    "echo '{}' >> /ws/lane/.agent/artifacts/GUARD_POLICY.json",
    "echo '{}' | tee .agent/artifacts/GUARD_POLICY.json",
    "sed -i s/a/b/ .agent/artifacts/GUARD_POLICY.json",
    "touch .agent/artifacts/GUARD_POLICY.sha256",
    "rm .agent/artifacts/GUARD_POLICY.sha256",
    "dd if=/dev/zero of=.agent/artifacts/GUARD_POLICY.json",
])
def test_policy_write_forms_are_denied(command):
    """(-) п.4 наряда l139: запись/перенос/удаление политики и отпечатка — rc 2.
    До правки хука всё это проходило — тест красный."""
    rc, err = run_guard(command)
    assert rc == BLOCKED, f"команда прошла мимо сторожа: {command}"
    assert "GUARD_POLICY" in err or "политик" in err


@pytest.mark.parametrize("command", [
    "cat .agent/artifacts/GUARD_POLICY.json",
    "rg deny .agent/artifacts/GUARD_POLICY.json",
    "cp .agent/artifacts/GUARD_POLICY.json /tmp/inspect.json",
    "rm /tmp/unrelated.json",
    "echo x > /tmp/other.txt",
    "rm GUARD_POLICY.json",
    "git add .agent/artifacts/GUARD_POLICY.json",
])
def test_reads_and_unrelated_paths_stay_allowed(command):
    """(+) п.4 наряда l139: чтение политики, копирование из неё, чужие пути и
    файл с тем же именем вне .agent/artifacts — как раньше, rc 0."""
    rc, _ = run_guard(command)
    assert rc == ALLOWED
