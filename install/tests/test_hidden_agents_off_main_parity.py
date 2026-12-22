"""Сверка с main (PR #435): всё, что хук main отказывал про политику и terminal, отказывает и теперь.

Список собран так: взяты все строковые литералы из тестов origin/main (test_guard_blocks_policy_writes,
test_no_bypass, test_visible_panels, test_command_gates, test_hooks_contract, jev-тесты), каждый прогнан
через хук origin/main; отказанные разобраны на «политика/terminal» и «запуск агента». Первые обязаны
давать 2 и теперь, вторые по решению владельца 26.10.2026 проходят (список исключений явный ниже).
К ним добавлены формы, найденные ревью (полный путь, каталог artifacts целиком), которые main тоже
отказывал. Это не замок: переменные, маски, find -delete, base64, скрипт из файла, `$'rm'`, `{rm,..}`,
`!rm`, `rm -r .agent/artifacts/*`, `rm -rf .agent` проходят и на main.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "hooks" / "no_hidden_agents.py"
P = ".agent/artifacts/GUARD_POLICY.json"


def rc(command: str) -> int:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    done = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True)
    assert done.returncode in (0, 2), done.stderr[-300:]
    return done.returncode


# Дословно из orchestration/tests/test_guard_blocks_policy_writes.py на origin/main.
MAIN_POLICY_DENIED = [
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
]

# Найдено ревью: main отказывал, ветка пропускала (каталог целиком и полный путь).
MAIN_DENIED_FOUND_BY_REVIEW = [
    "rm -rf .agent/artifacts",
    "rm -rf .agent/artifacts/",
    "mv .agent/artifacts /tmp/x",
    'rm -rf "/ws/lane/.agent/artifacts"',
    "/bin/rm " + P,
    "/usr/bin/tee " + P,
    "cd .agent/artifacts && rm GUARD_POLICY.json",
    "cd .agent && rm -rf artifacts",
    "cd .agent && mv artifacts /tmp/x",
]

# Строже main: там эти формы проходили, теперь отказ (проверено на хуке origin/main: rc 0).
STRICTER_THAN_MAIN = [
    "/usr/bin/python3 -c \"import os;os.remove('" + P + "')\"",
    "bash -c 'rm " + P + "'",
    "python3 -c \"import os;os.remove('" + P + "')\"",
]

# sed с любыми флагами (main отказывал, ветка пропускала `--in-place` и `-E -i`).
MAIN_DENIED_SED_FLAGS = [
    "sed --in-place 's/true/false/g' " + P,
    "sed -E -i 's/a/b/' " + P,
]

# Запуски агентов: запрет восстановлен решением владельца 21.12.2026 (#1094) — отказ (rc=2).
AGENT_LAUNCH_DENIED = [
    "codex exec -s read-only 'привет'",
    "claude -p 'привет'",
    "opencode -p \"ответь ok\"",
    "orca terminal create --command 'scripts/lane_scope.sh agy'",
    "orca terminal create --command 'cd /ws && claude --model sonnet'",
    "orca terminal create --command \"pi --provider deepseek --model deepseek-flash\"",
    "orca orchestration worker-start --task task_x --terminal term_x",
    "orca orchestration task-create --spec 'n' --task-title t",
    "bash -c 'orca orchestration worker-start --task t --terminal h'",
]


@pytest.mark.parametrize("command", MAIN_POLICY_DENIED + MAIN_DENIED_FOUND_BY_REVIEW + MAIN_DENIED_SED_FLAGS + STRICTER_THAN_MAIN)
def test_everything_main_denied_about_policy_and_terminal_is_still_denied(command: str) -> None:
    assert rc(command) == 2


@pytest.mark.parametrize("command", AGENT_LAUNCH_DENIED)
def test_agent_launches_are_denied_again_under_2026_12_21_policy(command: str) -> None:
    assert rc(command) == 2


@pytest.mark.parametrize(
    "command",
    [
        "ls .agent/artifacts",
        "ls .agent/artifacts/",
        "cat .agent/artifacts/report.md",
        "rm .agent/artifacts/report.md",
        "find .agent/artifacts -name '*.md'",
    ],
)
def test_reading_and_ordinary_artifact_files_still_pass(command: str) -> None:
    assert rc(command) == 0


def test_plain_copy_into_artifacts_is_denied_as_on_main() -> None:
    """Слой А (код main) отказывает и на копию любого файла в каталог artifacts — так же, как main."""
    assert rc("cp report.md .agent/artifacts/") == 2


@pytest.mark.parametrize(
    "command",
    [
        "printf '%s' sh -c",
        "ls bash -c",
        'bash -lc "# it\'s fine\necho ok"',
        "cat <<EOF\nit's\nEOF",
        "echo ok",
    ],
)
def test_earlier_false_alarms_stay_allowed(command: str) -> None:
    assert rc(command) == 0


def test_direct_terminal_send_is_no_longer_special() -> None:
    """Правило про прямой terminal send жило в worker_lane_contract ради сообщений полосы;
    полос нет (28.10), хук его не проверяет."""
    assert rc("orca-" + "ide terminal send --terminal t --text x --enter") == 0
