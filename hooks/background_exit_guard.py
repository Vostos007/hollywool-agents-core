#!/usr/bin/env python3
"""PreToolUse(Bash): фоновая команда, прячущая код выхода в `echo <$?>`.

Замер 21.12.2026 (с 07.12): 101 из 1857 фоновых Bash кончается хвостом
`; echo <$?>`. Такой хвост всегда завершает команду кодом 0 (код echo),
уведомление говорит «completed (exit code 0)», хотя сама работа отказала;
21.12 так отказ ревью выглядел успехом.

Отказ только когда одновременно: tool_name == Bash, tool_input.run_in_background
ровно True, и последняя непустая строка command целиком - `echo <$?>` либо
кончается на `; echo <$?>`, где <$?> - одно слово или закрытая строка в кавычках.
Разборщика bash нет. Всё вне этого вида — молчаливый пропуск (rc 0, пусто), как
у no_named_subagents.py. Heredoc отдельно не разбирается: закрытый кончается своей
меткой, поэтому `echo <$?>` в его теле последней строкой не бывает, а после метки
это уже настоящий хвост (41 из 101 случая архива). Сомнительное пропускается без
разбора (DOUBT_RE): слова, после которых bash может выйти до echo, и строка,
кончающаяся на `&&` или `|`. В одинарных кавычках `$?` не раскрывается, но код
выхода echo всё равно прячет работу — тоже отказ.
"""

import json
import re
import sys

REASON = (
    "Фоновая команда с хвостом `echo <$?>` всегда завершается кодом 0: "
    "уведомление скажет «completed (exit code 0)», даже когда работа отказала "
    "(замер 21.12.2026 с 07.12: такой хвост у 101 из 1857 фоновых Bash; 21.12 так отказ "
    "ревью выглядел успехом). Замени хвост на `rc=$?; echo rc=$rc; exit $rc`."
)

# Последняя команда целиком: `echo <слово или закрытая строка с $?>`, до 200 знаков.
# Больше на строке после echo ничего нет, поэтому хвост не может быть куском
# чужого многострочного аргумента: его закрывающая кавычка стояла бы здесь же.
ECHO_MAX = 200
ECHO_RE = re.compile(
    r"echo[ \t]+(?:[^\s;|&()<>'\"#]*\$\?[^\s;|&()<>'\"#]*|'[^']*\$\?[^']*'|\"[^\"]*\$\?[^\"]*\")")
# Сомнение = пропуск, bash не разбирается: ложный отказ хуже промаха. Любой из этих
# признаков где угодно в команде (в кавычках и комментариях тоже) - пропуск:
DOUBT_RE = re.compile(
    # слова, после которых команда может завершиться раньше echo
    r"\b(?:set|trap|exit|exec|return|errexit|pipefail|shopt|source|eval|readonly|p?kill|killall"
    r"|declare|typeset|UID|EUID|PPID|BASHOPTS|SHELLOPTS)\b"
    r"|(?:^|[;&|({])[ \t]*\.[ \t]"      # `. файл`
    r"|\bbash[ \t]+-[A-Za-z]*[eu]"      # `bash -e`
    # строка кончается на `&&`, `|`, `||`, `|&`: следующая - её продолжение
    r"|(?:&&|\||\|&)[ \t]*(?:#[^\n]*)?$",
    re.MULTILINE)
# Подстановки, обрывающие bash с ошибкой, - и в самом echo: `$((1/0))`, `$[1/0]`, `a[1/0]=`,
# `${X?}`, `${!X}`. Из `${...}` доверие только простым: `${X}`, `${X:-y}`, `${X+y}`, `${X%y}`, `${X#y}`, `${X/y}`.
FATAL_EXPANSION_RE = re.compile(
    r"\(\(|\$\[|\]\+?=|\$\{(?!(?:[A-Za-z_]\w*|\d+)(?:\}|:?[-+]|[%#/]))", re.ASCII)


def hides_exit_code(command: str) -> bool:
    """Команда прячет код выхода: узкая форма последней строки без сомнительных признаков."""
    command = command.replace("\\\n", "")  # как bash: перенос после обратной черты
    lines = [line for line in command.splitlines() if line.strip()]
    if not lines:
        return False
    before, _, last = lines[-1].rpartition(";")
    last = last.strip()
    if len(last) > ECHO_MAX or ECHO_RE.fullmatch(last) is None:
        return False
    # `\;` - обычный знак, а не конец команды; `#` - echo может быть в комментарии
    if before.endswith("\\") or "#" in before:
        return False
    work = "\n".join([*lines[:-1], before])  # слово exit в самом echo безвредно
    return DOUBT_RE.search(work) is None and FATAL_EXPANSION_RE.search(command) is None


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
    except Exception:
        return 0
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return 0
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    if tool_input.get("run_in_background") is not True:
        return 0
    command = tool_input.get("command")
    if not isinstance(command, str) or not hides_exit_code(command):
        return 0
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": REASON,
        }
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
