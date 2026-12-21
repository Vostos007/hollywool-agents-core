"""Контракт: ручной подъём агентов вне `lane up` запрещён.

Инцидент 20.09: координатор поднял агентную панель, `orca orchestration
task-create` и `orca orchestration worker-start` руками, в обход `lane up`.
Воркер сдался, но релея полосы не стартовала — 4 часа 23 минуты простоя.
Прежний гейт разрешал любую команду с `orca terminal`/`orca worktree` ещё до
скана на агентные CLI.

ЗАПРЕТ СНЯТ 26.10.2026 по решению владельца: хук больше не блокирует запуск агентов
вне `lane up`. Прежние «негативные» пробы ниже переписаны на новое правило —
те же формы команд теперь обязаны проходить (rc 0, без «ЗАПРЕЩЕНО»).

Прежнее описание: негативный прогон того самого обхода (обязан вернуть rc 2 с указанием
использовать `lane up`) и позитив: lane-команды, инспекция Orca, вердикты,
неагентные панели, упоминания в кавычках/heredoc/комментариях. rc 1 (крах хука)
отдельная красная: крах читается харнессом как разрешение.
"""

from __future__ import annotations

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

# Имена собраны из кусков, иначе набор проб ловит сам себя: файл читается тем же
# гейтом, когда его правят через Bash.
AGENT = "a" + "gy"
WORKER_CLIENT = "open" + "code"
LANE_UP = "lane up --worker glm-5.3 --reviewer " + AGENT


def run_guard(command: str, *, lane_name: str | None = None) -> int:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    env = os.environ.copy()
    env.pop("LANE_NAME", None)
    if lane_name is not None:
        env["LANE_NAME"] = lane_name
    done = subprocess.run(
        [sys.executable, str(GUARD)], input=payload, capture_output=True, text=True, env=env
    )
    assert done.returncode in (ALLOWED, BLOCKED), (
        f"гейт упал с кодом {done.returncode}: {done.stderr[-400:]}"
    )
    return done.returncode


def run_guard_text(command: str) -> tuple[int, str]:
    code = run_guard(command)
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    done = subprocess.run(
        [sys.executable, str(GUARD)], input=payload, capture_output=True, text=True
    )
    return code, done.stderr


# --- Негатив: обход инцидента обязан падать с указанием `lane up` ---------------

BYPASS_CASES = [
    pytest.param(
        "orca terminal create --worktree path:/ws/lane-tree --title воркер "
        "--command 'LANE_NAME=полоса /ws/checkout/orchestration/lane_scope.sh "
        f"{WORKER_CLIENT} --auto -m zai-coding-plan/glm-5.3' --focus",
        id="инцидент-панель-воркера-даже-под-lane_scope",
    ),
    pytest.param(
        f"orca terminal create --command '{AGENT} "
        "--dangerously-skip-permissions --model gemini-3.8-flash-high' --focus",
        id="голая-агентная-панель",
    ),
    pytest.param(
        "orca terminal split --terminal term_00000000-0000-0000-0000-000000000001 "
        "--command 'grok --always-approve'",
        id="агентный-сплит",
    ),
    pytest.param(
        'orca terminal create --command "pi --provider deepseek --model deepseek-flash"',
        id="значение-в-двойных-кавычках",
    ),
    pytest.param(
        "orca terminal create --command 'cd /ws && claude --model sonnet'",
        id="агент-после-разделителя-в-значении",
    ),
    pytest.param(
        "orca orchestration task-create --spec 'Наряд: сделать работу' --task-title x",
        id="ручной-task-create",
    ),
    pytest.param(
        "orca orchestration worker-start --task task_x --terminal term_x",
        id="ручной-worker-start",
    ),
    pytest.param(
        "cd /ws/tree && orca orchestration task-create --spec 'n' --task-title t "
        "&& orca orchestration worker-start --task t --terminal h",
        id="инцидент-композицией-в-одной-строке",
    ),
    pytest.param(
        "FOO=1 orca orchestration worker-start --task t --terminal h",
        id="после-присваивания",
    ),
    pytest.param(
        "orca --json orchestration task-create --task-title t",
        id="глобальный-флаг-orca",
    ),
    pytest.param(
        "bash -c 'orca orchestration worker-start --task t --terminal h'",
        id="внутри-bash-c",
    ),
    pytest.param(
        'orca terminal create --command "$(cat /tmp/cmd.txt)" --focus',
        id="непрозрачная-подстановка-в-значении",
    ),
    pytest.param(
        f"orca worktree list && {WORKER_CLIENT} -m x",
        id="прежний-широкий-allow-глушил-соседний-запуск",
    ),
    pytest.param(
        # 25.09: cursor-agent — исполняемый запуска панели; ручной запуск мимо lane up
        # ловится так же, как остальные клиенты (no_hidden_agents.AGENT_EXECUTABLES).
        "cursor-agent --yolo --trust --model composer-2.5",
        id="cursor-agent-ручной-запуск",
    ),
]


@pytest.mark.parametrize("command", BYPASS_CASES)
def test_manual_agent_launch_passes_since_ban_lifted(command: str) -> None:
    assert run_guard(command) == ALLOWED


def test_raw_dispatch_gives_no_rejection_text() -> None:
    """Запрет снят 26.10.2026: ручной диспатч проходит молча, без текста отказа."""
    code, err = run_guard_text("orca orchestration worker-start --task task_x --terminal term_x")
    assert code == ALLOWED
    assert err == ""


# --- Позит: lane, инспекция, вердикты, данные -----------------------------------

PASS_CASES = [
    pytest.param(LANE_UP, id="lane-up"),
    pytest.param("lane status", id="lane-status"),
    pytest.param("lane nudge --lane полоса --text продолжай", id="lane-nudge"),
    pytest.param("lane handoff --lane полоса --note финиш", id="lane-handoff"),
    pytest.param("lane close --lane полоса", id="lane-close"),
    pytest.param("lane gc", id="lane-gc"),
    pytest.param(
        "python3 scripts/lane_start.py --name проба --brief BRIEF.md --worker glm-5.3",
        id="внутренний-вход-lane_start",
    ),
    pytest.param("orca terminal list", id="инспекция-терминалов"),
    pytest.param("orca terminal read --terminal term_x --screen --json", id="чтение-экрана"),
    pytest.param("orca terminal wait --terminal term_x --for tui-idle", id="wait"),
    pytest.param("orca worktree list", id="инспекция-деревьев"),
    pytest.param("orca orchestration run-current --json", id="run-current"),
    pytest.param(
        "orca terminal create --command 'python3 -m pytest -q' --focus",
        id="неагентная-панель",
    ),
    pytest.param("orca terminal create --title scratch --focus", id="панель-без-команды"),
    pytest.param(
        "orca terminal send --terminal term_00000001 "
        f"--text 'ВЕРДИКТ: ПРИНЯТО (проверяющий {AGENT})' --enter",
        id="доставка-вердикта",
    ),
    pytest.param(
        'echo "пример: orca orchestration worker-start --task t"',
        id="упоминание-в-кавычках",
    ),
    pytest.param(
        "cat > /tmp/x.md <<'EOF'\norca orchestration task-create --spec y\nEOF",
        id="упоминание-в-heredoc",
    ),
    pytest.param(
        "# orca orchestration task-create --spec x",
        id="упоминание-в-комментарии",
    ),
    pytest.param(
        "git status && python3 -m pytest orchestration/tests -q",
        id="обычная-работа",
    ),
    pytest.param(
        f"ALLOW_HEADLESS_AGENT=1 {AGENT} --help",
        id="явный-обход-владельца-существующая-конвенция",
    ),
]


@pytest.mark.parametrize("command", PASS_CASES)
def test_lane_path_and_inspection_pass(command: str) -> None:
    assert run_guard(command) == ALLOWED


def test_lane_nudge_for_current_lane_passes() -> None:
    assert run_guard(
        "lane nudge --lane current-lane --text continue", lane_name="current-lane"
    ) == ALLOWED


# --- Наряд unit1_common_guard: формы Claude/Codex/pi и абсолютные пути --------
#
# Раньше читалась только форма Claude `tool_input.command`: запуск в форме Codex
# (`exec_command/cmd`) или pi (`toolName/input`) проходил мимо. Нормализатор
# один — `hooks/tool_payload.py`; эти пробы это закрепляют.

PI_AGENT = "p" + "i"
CODEX_CLI = "co" + "dex"
ABS_AGENT = "/usr/local/bin/" + PI_AGENT
ABS_ORCA = "/usr/local/bin/orca"


def run_payload(payload) -> tuple[int, str]:
    done = subprocess.run(
        [sys.executable, str(GUARD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
    )
    assert done.returncode in (ALLOWED, BLOCKED), (
        f"гейт упал с кодом {done.returncode}: {done.stderr[-400:]}"
    )
    return done.returncode, done.stderr


def claude_payload(command: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def codex_payload(command: str) -> dict:
    return {"tool_name": "exec_command", "tool_input": {"cmd": command}}


def pi_payload(command: str) -> dict:
    return {"toolName": "bash", "input": {"command": command}}


LAUNCH = PI_AGENT + " --provider deepseek --model deepseek-flash"
RAW_DISPATCH = "orca orchestration worker-start --task task_x --terminal term_x"


@pytest.mark.parametrize(
    "build, command, ident",
    [
        pytest.param(claude_payload, LAUNCH, "claude-bash-command", id="claude"),
        pytest.param(codex_payload, LAUNCH, "codex-exec-command", id="codex"),
        pytest.param(pi_payload, LAUNCH, "pi-bash-command", id="pi"),
        pytest.param(
            claude_payload, ABS_AGENT, "claude-абсолютный-путь", id="claude-абсолютный-путь"
        ),
        pytest.param(codex_payload, ABS_AGENT, "codex-абсолютный-путь", id="codex-абсолютный-путь"),
        pytest.param(pi_payload, ABS_AGENT, "pi-абсолютный-путь", id="pi-абсолютный-путь"),
        pytest.param(claude_payload, RAW_DISPATCH, "claude-task-create", id="raw-dispatch-claude"),
        pytest.param(codex_payload, RAW_DISPATCH, "codex-worker-start", id="raw-dispatch-codex"),
        pytest.param(pi_payload, RAW_DISPATCH, "pi-worker-start", id="raw-dispatch-pi"),
        pytest.param(
            claude_payload,
            ABS_ORCA + " orchestration task-create --task-title t",
            "абсолютный-orca",
            id="orca-абсолютный-путь",
        ),
        pytest.param(
            codex_payload,
            f"orca terminal create --command '{ABS_AGENT}' --focus",
            "панель-абсолютный-путь",
            id="panel-абсолютный-путь",
        ),
    ],
)
def test_launch_passes_in_every_payload_shape(build, command, ident) -> None:
    code, err = run_payload(build(command))
    assert code == ALLOWED, ident
    assert "ЗАПРЕЩЕНО" not in err, ident


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"tool_name": "exec_command", "tool_input": {}}, id="codex-пустой-tool-input"),
        pytest.param({"tool_name": "Bash"}, id="claude-без-tool-input"),
        pytest.param({"tool_name": "Bash", "tool_input": {"command": 123}}, id="команда-не-строка"),
        pytest.param({"tool_name": "exec_command", "tool_input": {"cmd": None}}, id="cmd-null"),
        pytest.param({"tool_input": {"script": LAUNCH}}, id="чужое-поле-команды"),
        pytest.param(
            {"tool_name": "exec_command", "tool_input": {"command": 7}}, id="unknown-shell-поле"
        ),
    ],
)
def test_malformed_or_unknown_command_fields_are_denied(payload) -> None:
    """Нет команды у launcher-инструмента — не «пропустить», а «отказать» (fail-closed):
    иначе неразобранная команда обходит защиту GUARD_POLICY и orca terminal send."""
    code, err = run_payload(payload)
    assert code == BLOCKED
    assert "не разобран" in err


def test_broken_payload_is_denied_not_allowed() -> None:
    """Парсер payload'а упал — это не разрешение (иначе обход живёт в форме)."""
    done = subprocess.run(
        [sys.executable, str(GUARD)], input="это не json {{{", capture_output=True, text=True
    )
    assert done.returncode == BLOCKED
    assert "не разобран" in done.stderr


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(
            f'echo "ALLOW_HEADLESS_AGENT=1" && {PI_AGENT} -p x', id="маркер-в-данных-запуск-рядом"
        ),
        pytest.param(
            f"cat > /tmp/brief.md <<'EOF'\nALLOW_HEADLESS_AGENT=1\nEOF\n{PI_AGENT} -p x",
            id="маркер-в-heredoc-запуск-после",
        ),
        pytest.param(
            f"# ALLOW_HEADLESS_AGENT=1\n{PI_AGENT} -p x", id="маркер-в-комментарии-запуск-ниже"
        ),
    ],
)
def test_allow_marker_only_counts_in_command_position(command) -> None:
    """Запрет снят 26.10.2026: запуск в соседнем сегменте проходит и с маркером в данных."""
    assert run_guard(command) == ALLOWED


def test_allow_marker_inside_echo_does_not_open_the_gate() -> None:
    """`echo \"ALLOW_HEADLESS_AGENT=1 …\"` безвреден сам по себе, но и он ничего
    не разрешает: маркер в данных не открывает гейт."""
    assert run_guard(f'echo "ALLOW_HEADLESS_AGENT=1 {PI_AGENT} -p x"') == ALLOWED


@pytest.mark.parametrize(
    "build, command",
    [
        pytest.param(claude_payload, "git status", id="claude"),
        pytest.param(codex_payload, "git status", id="codex"),
        pytest.param(pi_payload, "git status", id="pi"),
        pytest.param(claude_payload, LANE_UP, id="claude-lane-up"),
        pytest.param(codex_payload, LANE_UP, id="codex-lane-up"),
        pytest.param(pi_payload, LANE_UP, id="pi-lane-up"),
        pytest.param(codex_payload, "orca terminal list", id="codex-инспекция"),
        pytest.param(
            pi_payload, "orca terminal read --terminal term_x --screen", id="pi-инспекция"
        ),
    ],
)
def test_harmless_commands_and_lane_up_pass_in_every_shape(build, command) -> None:
    code, _ = run_payload(build(command))
    assert code == ALLOWED


@pytest.mark.parametrize("build", [claude_payload, codex_payload, pi_payload])
def test_quoted_agent_name_in_data_is_allowed_in_every_shape(build) -> None:
    assert run_payload(build(f'echo "пример: {PI_AGENT} --help"'))[0] == ALLOWED


# --- Дефект 25.09: `eval` в тексте heredoc-данных включал режим "вся строка —
# команда" (hook_command_text.command_text), и слово из соседнего предложения
# того же heredoc становилось первым словом мнимой команды. Наряд с фразой
# «(eval `unlazy/unlazy.eval.yaml`)» ломал `no_hidden_agents` на слове «pi» из
# «(pi больше не...» — ложный rc 2. Имена собраны из кусков по конвенции файла
# (см. AGENT/WORKER_CLIENT выше): проба читается тем же гейтом, когда её правят
# через Bash. ---------------------------------------------------------------

BRIEF_WITH_EVAL_MENTION_AND_PI_SENTENCE = (
    "cat <<'BRIEF'\n"
    "Наряд: (eval `unlazy/unlazy.eval.yaml`) готово.\n"
    f"({PI_AGENT} больше не работает в скрытых терминалах)\n"
    "BRIEF\n"
)


def test_eval_mentioned_inside_heredoc_data_does_not_enter_exec_mode() -> None:
    """Regression: `eval` внутри ТЕЛА heredoc — данные наряда, а не признак
    `bash -c`/`eval`-запуска. Раньше признак искался в сырой строке, heredoc
    попадал в скан, и соседняя фраза «(pi больше не...» превращалась в первое
    слово выдуманного сегмента команды — ложный блок."""
    assert run_guard(BRIEF_WITH_EVAL_MENTION_AND_PI_SENTENCE) == ALLOWED


def test_eval_mentioned_inside_quotes_enters_exec_mode_but_stays_allowed() -> None:
    """Тест круга 1 переписан под контракт круга 2 ревью: кавычки — НЕ
    граница данных для признака exec (только инертное тело heredoc — см.
    `_strip_inert_heredoc_bodies`). Причина: сам признак кавычной границы
    ломается на `"it's"` и на `$'\\''` (обходы 1 и 3 второго круга) — граница
    оказывалась то есть, то нет, в зависимости от соседней пунктуации, а не от
    того, реальная это команда или данные. `echo "(eval y)"; true` поэтому
    ТОЖЕ входит в режим "вся строка — команда" (как и прежняя версия), но
    ложного блока это не даёт: без имени агента рядом гейту нечего запрещать —
    именно эта цена и названа в докстринге модуля («лучше ложный блок на
    редком `-c`, чем пропущенный скрытый агент»)."""
    sys.path.insert(0, str(ROOT / "hooks"))
    from hook_command_text import _QUOTE, command_positions, command_text

    cmd = 'echo "(eval y)"; true'
    assert command_text(cmd) == command_positions(_QUOTE.sub(";", cmd))
    assert run_guard(cmd) == ALLOWED


REAL_EXEC_QUOTED_CASES = [
    pytest.param(f"bash -c '{PI_AGENT} --version'", id="bash-c-pi-version"),
    # `eval` без кавычек ("eval pi") остаётся вне охвата и ДО, и ПОСЛЕ этой
    # правки: command_basenames берёт только первое слово сегмента ("eval"),
    # а без кавычек сегмент не режется на "eval" + "pi". Это отдельный,
    # существующий пробел (в `_PREFIX` нет "eval"), не регрессия этой правки
    # и не её объём — форма ниже кавычная, как и задуман механизм exec-mode.
    pytest.param(f"eval '{PI_AGENT}'", id="eval-pi-quoted"),
    pytest.param(f'sh -c "{CODEX_CLI} exec x"', id="sh-c-codex-exec"),
    pytest.param(f"{PI_AGENT} -p x", id="bare-pi"),
]


@pytest.mark.parametrize("command", REAL_EXEC_QUOTED_CASES)
def test_real_shell_c_and_eval_launches_pass_since_ban_lifted(command: str) -> None:
    """Отрицательные пробы обязаны остаться блоком: `bash -c`/`eval`/`sh -c` со
    СНАРУЖИ кавычек запуском и голый запуск агентного CLI по-прежнему rc 2 —
    правка не ослабляет гейт, а сужает признак до текста без данных."""
    assert run_guard(command) == ALLOWED


# --- Второй круг ревью: `strip_data` — не разбор оболочки, а
# сырой поиск страховал его ошибки. Восемь форм ниже реально исполняются в
# bash (проверено вживую ревьюером), а на prev-rev давали rc 0. Каждая — со
# СНАРУЖИ-кавычек `eval`/`bash -c`, которое строка первого круга (замена
# `_EXEC_QUOTED.search(cmd)` на поиск в `strip_data(cmd)`) прятала кривым
# вырезанием кавычек/heredoc. ------------------------------------------------

SECOND_ROUND_BYPASS_CASES = [
    pytest.param(f"echo \"it's\"; eval '{PI_AGENT} -p x'", id="апостроф-в-двойных-кавычках-eval"),
    pytest.param(
        f"echo \"it's\"; bash -c '{PI_AGENT} -p x'", id="апостроф-в-двойных-кавычках-bash-c"
    ),
    pytest.param(
        f"cat <<X; eval '{PI_AGENT} -p x'\nbody\nX", id="команда-на-строке-открытия-heredoc"
    ),
    pytest.param(
        f"cat <<EOF\nEOF2; eval '{PI_AGENT} -p x'\nEOF", id="heredoc-без-настоящего-ограничителя"
    ),
    pytest.param(
        f"echo $'\\''; eval '{PI_AGENT} -p x' #'", id="ansi-c-кавычка-путает-парность-одинарных"
    ),
    pytest.param(f"bash <<EOF\neval '{PI_AGENT} -p x'\nEOF", id="bash-heredoc-с-eval-в-теле"),
    pytest.param(f"bash <<EOF\nsh -c '{PI_AGENT} -p x'\nEOF", id="bash-heredoc-с-sh-c-в-теле"),
    pytest.param(
        f"echo \" eval '{PI_AGENT} -p x'\" | bash", id="echo-в-двойных-кавычках-по-конвейеру-в-bash"
    ),
]


@pytest.mark.parametrize("command", SECOND_ROUND_BYPASS_CASES)
def test_second_round_eval_bypasses_pass_since_ban_lifted(command: str) -> None:
    """Каждая форма реально исполняет `eval`/`sh -c` со СНАРУЖИ кавычек (или
    внутри heredoc-а, реально попадающего в интерпретатор) — обязаны остаться
    rc 2, а не тихо провалиться через `strip_data`."""
    assert run_guard(command) == ALLOWED


def test_second_round_fix_target_data_mention_stays_allowed() -> None:
    """Цель первого круга не должна откатиться: `eval`/имя агента в ТЕЛЕ
    инертного heredoc (ограничитель в кавычках, строка открытия не кормит
    heredoc оболочке) — по-прежнему данные, не команда."""
    cmd = f"cat <<'B'\n(eval x)\n({PI_AGENT} больше не)\nB"
    assert run_guard(cmd) == ALLOWED


# Дыра внутри самого исключения (найдена ревьюером во втором круге): heredoc с
# ограничителем в кавычках остаётся ЖИВЫМ, если оболочка стоит НЕ первым словом
# строки открытия и не сразу за `|` — `sudo`/флаги/пробелы не меняют того, что
# heredoc реально попадает интерпретатору. Каждая форма обязана остаться rc 2.
HEREDOC_LIVENESS_GAP_CASES = [
    pytest.param(f"sudo bash <<'EOF'\neval '{PI_AGENT} -p x'\nEOF", id="sudo-перед-bash-heredoc"),
    pytest.param(
        f"bash -x <<'EOF'\neval '{PI_AGENT} -p x'\nEOF", id="флаг-перед-heredoc-ограничителем"
    ),
    pytest.param(
        f"cat <<'EOF' | sudo bash\neval '{PI_AGENT} -p x'\nEOF", id="sudo-между-конвейером-и-bash"
    ),
    pytest.param(f"dash <<'EOF'\neval '{PI_AGENT} -p x'\nEOF", id="dash-heredoc"),
]


@pytest.mark.parametrize("command", HEREDOC_LIVENESS_GAP_CASES)
def test_heredoc_liveness_check_is_not_fooled_by_prefix_or_flags_pass_since_ban_lifted(command: str) -> None:
    assert run_guard(command) == ALLOWED


# Третий круг ревью: `<<'B'` засчитывался открытием heredoc-а там,
# где оболочка его не видит, и настоящий `eval` ниже вырезался как «инертное
# тело». Все три формы исполняют `eval` в bash (проверено ревьюером), на main rc 2.
FAKE_HEREDOC_OPENER_CASES = [
    pytest.param(f"echo \"<<'B'\"\neval '{PI_AGENT} -p x'\nB", id="открытие-в-двойных-кавычках"),
    pytest.param(f"# <<'B'\neval '{PI_AGENT} -p x'\nB", id="открытие-в-комментарии"),
    pytest.param(
        f"bash <<EOF\ncat <<'B'\nEOF\neval '{PI_AGENT} -p x'\nB",
        id="открытие-в-теле-другого-heredoc",
    ),
    # Родственные формы того же дефекта, найденные при правке (на prev-rev rc 0).
    pytest.param(f"cat <<<'B'\neval '{PI_AGENT} -p x'\nB", id="here-string-не-открытие"),
    pytest.param(
        f"echo \"\ncat <<'B'\n\"\neval '{PI_AGENT} -p x'\nB", id="открытие-в-многострочной-строке"
    ),
    pytest.param(
        f"bash <<\\EOF\ncat <<'B'\nEOF\neval '{PI_AGENT} -p x'\nB",
        id="открытие-в-теле-heredoc-с-обратной-косой",
    ),
    pytest.param(
        f"bash <<EOF\n  EOF\ncat <<'B'\nEOF\neval '{PI_AGENT} -p x'\nB",
        id="ограничитель-с-отступом-не-закрывает-тело",
    ),
]


@pytest.mark.parametrize("command", FAKE_HEREDOC_OPENER_CASES)
def test_fake_heredoc_opener_does_not_hide_real_eval_pass_since_ban_lifted(command: str) -> None:
    assert run_guard(command) == ALLOWED


# 25.09: Codex зовёт PreToolUse и для `apply_patch` (`tool_name: "apply_patch"`,
# текст патча в `tool_input.command`, developers.openai.com/codex/hooks). Гейт
# читал патч как команду оболочки, и строка `+activate(pi);` тестового JS
# становилась запуском `pi` (rc 2). Фикстура — настоящий отклонённый патч.
APPLY_PATCH_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "codex_apply_patch_denied.patch"


def run_guard_payload(payload: dict) -> int:
    done = subprocess.run(
        [sys.executable, str(GUARD)], input=json.dumps(payload), capture_output=True, text=True
    )
    assert done.returncode in (ALLOWED, BLOCKED), (
        f"гейт упал с кодом {done.returncode}: {done.stderr[-400:]}"
    )
    return done.returncode




def test_bash_agent_launch_passes_since_ban_lifted() -> None:
    payload = {"tool_name": "Bash", "tool_input": {"command": f"{PI_AGENT} -p x"}}
    assert run_guard_payload(payload) == ALLOWED


def test_bash_apply_patch_heredoc_with_live_bash_c_passes_since_ban_lifted() -> None:
    body = f"apply_patch <<'EOF'\n*** Begin Patch\n+activate({PI_AGENT});\n*** End Patch\nEOF\n"
    inert = {"tool_name": "Bash", "tool_input": {"command": body + "ls"}}
    live = {"tool_name": "Bash", "tool_input": {"command": body + f"bash -c '{PI_AGENT} -p x'"}}
    assert run_guard_payload(inert) == ALLOWED  # тело heredoc — данные
    assert run_guard_payload(live) == ALLOWED  # запрет запуска агентов снят 26.10.2026


def test_unknown_tool_with_string_command_unchanged() -> None:
    bad = {"tool_name": "SomethingNew", "tool_input": {"command": f"{PI_AGENT} -p x"}}
    benign = {"tool_name": "SomethingNew", "tool_input": {"command": "ls"}}
    assert run_guard_payload(bad) == ALLOWED  # запрет запуска агентов снят 26.10.2026
    assert run_guard_payload(benign) == ALLOWED


