"""Хук background_exit_guard: фоновая Bash с хвостом `echo <$?>` отказана, код не спрятан.

Таблица отказов и пропусков решает хук в отдельном процессе (тот же путь,
что в работе Claude Code: stdin JSON -> решение). Поведенческая проверка для
команд таблицы отказов, где вместо работы стоит `false`: настоящий `bash -c`
возвращает 0 (код действительно спрятан), а с предложенной заменой хвоста
`rc=$?; echo rc=$rc; exit $rc` - 1 (код возвращается). Полный перебор
работа x соединение x хвост сверяет каждый отказ с настоящим bash;
отрицательный контроль - тот же перебор на ослабленном хуке обязан упасть.

Это не доказательство для всех команд bash: перебор покрывает свой набор форм.
Не проверено: доставка отказа до модели в живом Claude Code, установка записи
хука в живые настройки (свой файл install/tests/test_register_hook.py
проверяет только регистрацию).
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "hooks" / "background_exit_guard.py"
sys.path.insert(0, str(REPO / "hooks"))
import background_exit_guard as hook  # noqa: E402

REPLACEMENT = "rc=$?; echo rc=$rc; exit $rc"

# Таблица решений хука при run_in_background=True: (команда, отказ?).
BG_TABLE = [
    # отказы: хвост `; echo <$?>` или последняя строка `echo ...$?...`
    ("false; echo rc=$?", True),
    ('false; echo "rc=$?"', True),
    ("false; echo 'rc=$?'", True),
    ("false ; echo rc=$?", True),
    ("false; echo $?", True),
    ("make test; echo rc=$?", True),
    ("false\necho rc=$?", True),
    ("false; echo status=$?; echo rc=$?", True),
    ("false; echo rc=$?   ", True),
    ("echo $?", True),
    ("echo rc=$?", True),
    ('echo "exit=$?"', True),
    ('false; echo "exit $?"', True),
    # пропуски: правильный хвост, echo в середине, конвейер/перенаправление после echo
    ("false; rc=$?; echo rc=$rc; exit $rc", False),
    ("false; echo rc=$?; true", False),
    ("echo $?; false", False),
    ("false; echo rc=$? | tee /tmp/rc.log", False),
    ("false; echo rc=$?|tee /tmp/rc.log", False),
    ("false; echo rc=$? > /tmp/rc.log", False),
    ("false; echo rc=$?>>/tmp/rc.log", False),
    ("false; echo rc=$? # комментарий", False),
    # пропуски: вне узкой формы - код не спрятан или форма другая
    ("false && echo rc=$?", False),
    ("false; echo rc=$RC", False),
    ("false; echo готово", False),
    ("true\nexit 0", False),
    ("reecho rc=$?", False),
    ("echo", False),
    # echo продолжает прошлую строку: при отказе работы он не выполняется
    ("false &&\necho rc=$?", False),
    ("false && # пояснение\n\n# ещё\necho rc=$?", False),
    ("false && \\\necho rc=$?", False),
    ("false &&\ntrue; echo rc=$?", False),
    ("false \\\necho rc=$?", False),
    # перенос после `||` и `|` - сомнение, после `;` echo выполняется и прячет код
    ("false ||\necho rc=$?", False),
    ("false |\necho rc=$?", False),
    # ревью 21.12: heredoc с && в строке открытия, pipefail, обработчик ERR
    ("python3 - <<'PY' &&\nraise SystemExit(3)\nPY\necho rc=$?", False),
    ("set -o pipefail\nfalse |\necho rc=$?", False),
    ("trap 'exit $?' ERR\nfalse; echo rc=$?", False),
    # другие способы bash выйти до echo
    (". ./env.sh; echo rc=$?", False),
    ("source env.sh; echo rc=$?", False),
    (': "${NO_SUCH_VAR:?}"; echo rc=$?', False),
    ("x=$((1/0)); echo rc=$?", False),
    ('false; echo "${NO_SUCH_VAR:?} $?"', False),
    ("kill $$; echo rc=$?", False),
    ('python3 "${SCRIPT?SCRIPT is required}"; echo rc=$?', False),
    ("echo ${!NO_SUCH_VAR}; echo rc=$?", False),
    ("a[1/0]=2; echo rc=$?", False),
    ("a=([1/0]=2); echo rc=$?", False),
    ("declare -i x=1/0; echo rc=$?", False),
    ("UID=5; echo rc=$?", False),
    ("false &&" + " " * 24 + "# c\necho rc=$?", False),
    ('python3 "${HOME}/x.py" --d ${TMPDIR:-/tmp}/y ${A%.py}; echo rc=$?', True),
    ("false > ~/.local/state/x.log 2>&1; echo rc=$?", True),
    ("pytest . -q; echo rc=$?", True),
    ("false; \\\necho rc=$?", True),
    # set -e: команда завершится до echo со своим кодом
    ("set -e\nfalse\necho rc=$?", False),
    ("set -euo pipefail; false; echo rc=$?", False),
    ("set -o errexit\nfalse; echo rc=$?", False),
    ("set -o pipefail; false; echo rc=$?", False),
    ("set -u\nfalse; echo rc=$?", False),
    ("cd / && set -e\nfalse; echo rc=$?", False),
    ('cd "$PWD" && set -e; false; echo rc=$?', False),
    ("set -e\n# set +e\nfalse; echo rc=$?", False),
    # комментарий и собственный выход рядом с echo
    ("false # debug; echo rc=$?", False),
    # echo внутри многострочного аргумента
    ("grep -F 'false\necho rc=$?' /dev/null", False),
    ("grep -F 'false\nx; echo rc=$?' /dev/null", False),
    ("false || exit 3; echo rc=$?", False),
    ("false || exit 3\necho rc=$?", False),
    ("cd / || exit 3\nfalse; echo rc=$?", False),
    # последняя строка - комментарий
    ("exit 3\n# x; echo rc=$?", False),
    # heredoc: echo в теле - данные, последняя строка - метка
    ("cat > run.sh <<'EOF'\nfalse; echo rc=$?\nEOF", False),
    ("cat > run.sh <<'EOF'\nfalse\necho rc=$?\nEOF\n", False),
    ("cat > run.sh <<'EOF'\nfalse\necho rc=$?\nEOF\nbash run.sh", False),
    # heredoc закрыт, хвост после него прячет код
    ("bash -c 'cat <<EOF\nx\nEOF'; echo rc=$?", True),
    ("python3 - <<'EOF'\nraise SystemExit(3)\nEOF\necho rc=$?", True),
    ("cat > b.md <<'EOF'\nx\nEOF\nfalse > out 2>&1; echo rc=$?", True),
]

# Поведенческая проверка: команды таблицы отказов, где вместо работы стоит
# `false`, и та же команда с заменённым хвостом.
BEHAVIOR_TABLE = [
    ("false; echo rc=$?", f"false; {REPLACEMENT}"),
    ('false; echo "rc=$?"', f"false; {REPLACEMENT}"),
    ("false; echo 'rc=$?'", f"false; {REPLACEMENT}"),
    ("false ; echo rc=$?", f"false; {REPLACEMENT}"),
    ("false; echo $?", f"false; {REPLACEMENT}"),
    ("false\necho rc=$?", f"false\n{REPLACEMENT}"),
    ("false; echo status=$?; echo rc=$?", f"false; {REPLACEMENT}"),
]


def _bash(command: str, background=True):
    tool_input = {"command": command}
    if background:
        tool_input["run_in_background"] = True
    return json.dumps({"tool_name": "Bash", "tool_input": tool_input})


def _run(stdin_text: str):
    return subprocess.run([sys.executable, str(HOOK)], input=stdin_text,
                          capture_output=True, text=True, timeout=30)


def _assert_denied(r):
    assert r.returncode == 0 and "Traceback" not in r.stderr, r.stderr
    spec = json.loads(r.stdout)["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    assert spec["permissionDecision"] == "deny"
    return spec["permissionDecisionReason"]


def _assert_passed(r):
    assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), (r.stdout, r.stderr)


@pytest.mark.parametrize("command,denied", BG_TABLE)
def test_hook_process_decides_the_table(command, denied):
    if denied:
        reason = _assert_denied(_run(_bash(command)))
        assert REPLACEMENT in reason
    else:
        _assert_passed(_run(_bash(command)))


@pytest.mark.parametrize("command,fixed", BEHAVIOR_TABLE)
def test_bash_hides_the_code_and_the_replacement_restores_it(command, fixed):
    """Код действительно спрятан (bash -c -> 0), замена хвоста возвращает его (-> 1)."""
    hidden = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
    assert hidden.returncode == 0, (command, hidden.returncode)
    restored = subprocess.run(["bash", "-c", fixed], capture_output=True, text=True)
    assert restored.returncode == 1, (fixed, restored.returncode)


@pytest.mark.parametrize("command,denied", [
    row for row in BG_TABLE if row[0].startswith(("false &&", "false;", "false\n", "false ", "(set", "cd / ", "set ", "exit 3"))
    and not any(x in row[0] for x in ("/tmp", "готово", "$RC", "; true", "# комментарий", "false && # пояснение"))])
def test_denied_only_when_real_bash_loses_the_code(command, denied, tmp_path):
    """Сверка с настоящим bash: отказ только там, где упавшая работа даёт код 0."""
    (tmp_path / ".local" / "state").mkdir(parents=True)  # команды таблицы пишут в ~
    code = subprocess.run(["bash", "-c", command], capture_output=True, cwd=tmp_path,
                          env={**os.environ, "HOME": str(tmp_path)}).returncode
    assert code == 0 or not denied, (command, code)


@pytest.mark.parametrize("command", [
    "set -e\nset +e\nfalse; echo rc=$?", "false # set -e\necho rc=$?",
    "false <<'EOF'\nset -e\nEOF\necho rc=$?", "(set -e; false); echo rc=$?",
    "false 'exit'; echo rc=$?", "false '#'; echo rc=$?", "false ||\necho rc=$?",
    "false |\necho rc=$?", "false &&\ntrue; echo rc=$?", "set -u\nfalse; echo rc=$?",
    "set -o pipefail; false; echo rc=$?", "cd / || exit 3\nfalse; echo rc=$?"])
def test_doubtful_commands_are_passed_though_bash_loses_the_code(command):
    """Осознанная граница: код спрятан, но хук не разбирает bash и пропускает."""
    assert subprocess.run(["bash", "-c", command], capture_output=True).returncode == 0
    assert hook.hides_exit_code(command) is False


@pytest.mark.parametrize("stdin_text", [
    "", "{не json", "[]", "null",
    # передний план: run_in_background не ровно True - отказ формы не работает
    _bash("false; echo rc=$?", background=False),
    json.dumps({"tool_name": "Bash", "tool_input": {"command": "false; echo rc=$?"}}),
    json.dumps({"tool_name": "Bash", "tool_input": {"command": "false; echo rc=$?",
                                                    "run_in_background": "true"}}),
    json.dumps({"tool_name": "Bash", "tool_input": {"command": "false; echo rc=$?",
                                                    "run_in_background": 1}}),
    # другой инструмент
    json.dumps({"tool_name": "Edit", "tool_input": {"command": "false; echo rc=$?",
                                                    "run_in_background": True}}),
    # tool_input не словарь / команда не строка / пустая команда
    json.dumps({"tool_name": "Bash", "tool_input": "не словарь"}),
    json.dumps({"tool_name": "Bash", "tool_input": {"command": 5, "run_in_background": True}}),
    json.dumps({"tool_name": "Bash", "tool_input": {"run_in_background": True}}),
    json.dumps({"tool_name": "Bash", "tool_input": {"command": "", "run_in_background": True}}),
    json.dumps({"tool_name": "Bash", "tool_input": {"command": "  \n  ", "run_in_background": True}}),
])
def test_hook_process_skips_broken_or_foreground(stdin_text):
    _assert_passed(_run(stdin_text))


def test_deny_reason_names_the_measurement_and_the_incident():
    reason = _assert_denied(_run(_bash("false; echo rc=$?")))
    assert "101 из 1857" in reason
    assert "21.12.2026" in reason
    assert REPLACEMENT in reason


# Полный перебор: каждая работа с каждым соединением и каждым хвостом. Обещание хука
# одно: отказ команде без замечаний `bash -n` -> настоящий bash теряет код упавшей работы. Недоказанное: формы вне
# этого набора; промахи (код потерян, отказа нет) допустимы и здесь не проверяются.
WORKS = ["false", "false 'a;b'", "grep -F 'false", 'grep -F "false', "set -e; false",
         "cd \"$PWD\" && set -e; false", "set -e\n# set +e\nfalse", "bash -ec 'false'",
         "false # x", "false || exit 3", "(false)", "{ false; }", "if true; then false; fi",
         "cat <<'E' >/dev/null\nfalse\nE\nfalse", "cat <<'E' | grep q\nfalse", "$(false",
         "for i in 1; do false; done", "exec false", "false \\",
         "python3 - <<'E' &&\nraise SystemExit(3)\nE", "set -o pipefail\nfalse", "trap 'exit $?' ERR\nfalse",
         "set -u; $NO_SUCH_VAR", ": ${NO_SUCH_VAR:?}", ": ${NO_SUCH_VAR?нужна}", "echo ${!NO_SUCH_VAR}", "echo ${a.b}", "x=$[1/0]",
         "a[1/0]=2", "a=([1/0]=2)", "declare -i x=1/0", "typeset -r z=1; z=3", "UID=5", "x=abc; y=${x:0:-9}",
         "false \"${HOME}\" ${TMPDIR:-/tmp} ${HOME%/x} ${HOME#/} ${HOME/a/b}", "x=$((1/0))", "f() { exit 3; }; f", "kill $$",
         "eval 'exit 3'", "false |", "false | cat"]
JOINS = ["; ", ";", "\n", " &&\n", " && ", " ||\n", " |\n", " \\\n", "; \\\n", " # c\n", " && # c\n",
         "\n\n# c\n"]
TAILS = ["echo rc=$?", "echo 'rc=$?'", 'echo "rc=$?"', "echo $?", "echo rc=$?'", 'echo rc=$?"',
         "echo rc=$?' /dev/null", 'echo rc=$?" /dev/null', "echo rc=$?)", "echo rc=$? # c",
         "echo 'x'rc=$?''", "echo a 'rc=$?'", "echo rc=$?\nE", "echo rc=$?; false"]


def test_every_denial_is_a_lost_code_in_real_bash():
    denied = [w + j + t for w in WORKS for j in JOINS for t in TAILS
              if hook.hides_exit_code(w + j + t)]
    assert len(denied) > 100
    wrong = []
    for command in denied:
        r = subprocess.run(["bash", "-c", command], capture_output=True, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            # испорченная команда: ошибка синтаксиса или незакрытый heredoc
            syntax = subprocess.run(["bash", "-n", "-c", command], capture_output=True)
            if syntax.returncode == 0 and not syntax.stderr:
                wrong.append((command, r.returncode))
    assert not wrong


def test_exhaustive_check_catches_a_broken_guard(monkeypatch):
    """Отрицательный контроль: без проверок окружения echo перебор находит ложные отказы."""
    never = __import__("re").compile(r"(?!)")
    monkeypatch.setattr(hook, "DOUBT_RE", never)
    with pytest.raises(AssertionError):
        test_every_denial_is_a_lost_code_in_real_bash()


@pytest.mark.parametrize("command", [
    "echo " + " " * 100_000 + "$?" + " " * 100_000 + "| cat",
    "echo " + "$?" * 100_000, "a;" * 100_000 + "echo $?", "set " * 50_000 + "; echo $?",
    "set -" + "a" * 200_000 + "; echo $?", "bash " + " " * 200_000 + "; echo $?",
    "echo '" + "$?" * 100_000, "bash -" + "a" * 200_000 + "; echo $?", "|| # " * 50_000 + "\necho $?",
    "&& " * 70_000 + "\necho $?", ". " * 100_000 + "; echo $?", "${" * 100_000 + "; echo $?", "[" * 100_000 + "; echo $?",
    "[a" * 60_000 + "; echo $?", ";" + " " * 100_000 + "; echo $?", "\n" * 200_000 + "echo $?"])
def test_long_input_is_decided_fast(command):
    started = time.monotonic()
    hook.hides_exit_code(command)
    assert time.monotonic() - started < 2  # предел хука в настройках - 5 с
