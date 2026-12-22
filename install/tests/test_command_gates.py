"""Гейты команд: запуск блокируется, упоминание — нет.

Зачем тест, а не проба в черновиках. 06.09 автоформаттер удалил из
`no_hidden_agents.py` импорт, которым тот пользуется: хук стал падать с
`NameError`, код возврата 1 вместо 2 — то есть ПРОПУСКАЛ всё, включая голый
запуск агента. Поймала это только разовая проба, лежавшая во временном каталоге
сессии. Гейт, который ничем не проверяется, неотличим от выключенного, поэтому
пробы переехали сюда и ездят с репозиторием.

Отсюда же требование `rc in (0, 2)` в каждом случае: падение хука — это rc 1, и
проверка «заблокировал/не заблокировал» его не видит. Крах читается харнессом как
разрешение, значит крах обязан быть отдельной красной.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "hooks"
NO_HIDDEN_AGENTS = HOOKS / "no_hidden_agents.py"

# Имена собраны из кусков, иначе набор проб ловит сам себя: файл читается тем же
# гейтом, когда его правят через Bash.
AGENT = "a" + "gy"

BLOCKED = 2
ALLOWED = 0

def run_hook(hook: Path, command: str) -> int:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    done = subprocess.run(
        [sys.executable, str(hook)], input=payload, capture_output=True, text=True
    )
    # Крах хука — не «пропустил» и не «заблокировал», а сломанный гейт.
    assert done.returncode in (ALLOWED, BLOCKED), (
        f"{hook.name} упал с кодом {done.returncode}: {done.stderr[-400:]}"
    )
    return done.returncode


# --- no_hidden_agents: позиции команды против упоминаний в данных ---------------

LAUNCH_POSITIONS = [
    pytest.param(AGENT, id="голый-запуск"),
    pytest.param("opencode -m zai-coding-plan/glm-5.3", id="opencode-с-моделью"),
    pytest.param("codex exec -s read-only 'привет'", id="codex-exec"),
    pytest.param("claude -p 'привет'", id="claude-p"),
    pytest.param(f"cd /tmp && {AGENT}", id="после-разделителя"),
    pytest.param(f"bash -c '{AGENT} --help'", id="внутри-bash-c"),
    pytest.param(f'eval "{AGENT} --help"', id="внутри-eval"),
    # Живые позиции, мимо которых проходил якорь «начало строки или разделитель»
    # (замечание ревьюера на PR #707 в репозитории магазина).
    pytest.param(f"FOO=1 {AGENT} --help", id="после-присваивания"),
    pytest.param(f"if {AGENT} --help; then echo ok; fi", id="после-if"),
    pytest.param(f"OUT=$({AGENT} --help)", id="подстановка-команды"),
    pytest.param(f"OUT=`{AGENT} --help`", id="обратные-кавычки"),
    pytest.param(f"( {AGENT} --help )", id="подоболочка"),
    pytest.param(f"echo x | xargs {AGENT}", id="через-xargs"),
    pytest.param(f"env FOO=1 {AGENT} --help", id="через-env"),
    pytest.param(f"cd /tmp\n{AGENT} --help", id="вторая-строка-скрипта"),
    pytest.param(f"ALLOW_HEADLESS_AGENT=1 {AGENT}", id="обход-env-запрещён"),
]

DATA_MENTIONS = [
    pytest.param(
        "gh api graphql -f query='mutation{addComment(input:{body:\"оба прогона "
        f"воспроизвёл проверяющий ({AGENT}).\")}}){{id}}}}'",
        id="имя-в-тексте-комментария",
    ),
    pytest.param(f'echo "проверяющий — {AGENT}, поднимает воркер"', id="имя-в-двойных-кавычках"),
    pytest.param(
        f"cat > /tmp/brief.md <<'EOF'\n{AGENT}\ngit commit -m x\nEOF",
        id="имя-в-теле-heredoc",
    ),
    pytest.param(f"python3 -c \"print('{AGENT}')\"", id="имя-в-python-строке"),
    # Наряд task_23f52fa4962e: агентная панель руками больше НЕ разрешённый путь —
    # случай переехал в негативные (test_manual_agent_launch_is_rejected
    # orchestration/tests/test_no_bypass.py); неагентные панели и инспекция
    # остались здесь и ниже.
    pytest.param(
        "orca terminal create --command 'python3 -m pytest -q' --focus", id="неагентная-панель-orca"
    ),
    pytest.param("git status", id="обычная-команда"),
]


@pytest.mark.parametrize("command", LAUNCH_POSITIONS)
def test_hidden_agent_launch_is_blocked_in_every_command_position(command: str) -> None:
    # Запрет прямого запуска агентов восстановлен 21.12.2026 решением владельца (#1094).
    assert run_hook(NO_HIDDEN_AGENTS, command) == BLOCKED


@pytest.mark.parametrize("command", DATA_MENTIONS)
def test_agent_name_inside_data_is_allowed(command: str) -> None:
    assert run_hook(NO_HIDDEN_AGENTS, command) == ALLOWED
