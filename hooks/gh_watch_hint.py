#!/usr/bin/env python3
"""PreToolUse(Bash): сторож-подсказка на цикл или watch с gh (наряд load-plan, п.4).

Замер из наряда: лимит GitHub 5000 в час выбирали до нуля циклами sleep+gh в
сессиях агентов. Хук ничего не блокирует и ничего не переписывает: печатает
подсказку взять hw-ci wait — он ждёт CI одним циклом и берёт запросы из общей
доли на час (gh-budget, п.3 того же наряда).

Считается пожирателем: while/until/for, в теле одного из которых (между
do и done) стоят и sleep, и gh; `gh run watch`, `gh pr checks --watch`.
Одиночный `gh pr view` и текст в кавычках данных не считаются: разбор общий
с остальными гейтами (hook_command_text), кавычки и heredoc-ы вырезаются
до поиска; gh и sleep вне тела цикла не считаются, а `--watch` — только
отдельным аргументом самого gh, не значением чужого флага (например, --jq).
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hook_command_text import _HEREDOC  # noqa: E402
from tool_payload import is_agy_payload, normalize  # noqa: E402

HINT = ("подсказка: ожидание CI циклом sleep+gh выбирает общий лимит GitHub; "
        "используйте hw-ci wait — он ждёт одним циклом и уважает общую долю запросов")

# Флаги gh, за которыми стоит значение: следующее слово — данные, не флаг.
_VALUE_FLAGS = ("--jq", "--template", "-f", "--field", "-F", "--raw-field",
                "-R", "--repo", "-L", "--limit")
_LOOP_WORDS = ("while", "until", "for")
_LEAD_WORDS = ("while", "until", "for", "do", "then", "if")


def _segments(command: str) -> list[list[tuple[str, bool]]] | None:
    """Сегменты простых команд: список пар (слово, взято из кавычек/экрана).

    Разделители — как в оболочке: ;, &, |, (), перевод строки. Слово в
    кавычках — данные, не команда и не флаг. None — строка не разобралась.
    """
    try:
        lexer = shlex.shlex(_HEREDOC.sub(" ", command), posix=False,
                            punctuation_chars=";&|()\n")
        lexer.whitespace = lexer.whitespace.replace("\n", "")
        lexer.whitespace_split = True
        segments: list[list[tuple[str, bool]]] = [[]]
        for token in lexer:
            if token and all(c in ";&|()\n" for c in token):
                segments.append([])
                continue
            # несовпадение с сырым токеном — кавычки или экранирование: данные
            segments[-1].extend((word, token != word) for word in shlex.split(token))
    except ValueError:
        return None
    return segments


def _is_watch(words: list[tuple[str, bool]]) -> bool:
    """`--watch` и `run watch` считаются только отдельными аргументами gh,
    не значением предыдущего флага и не словом в кавычках."""
    if [word for word, _ in words[1:3]] == ["run", "watch"]:
        return True
    if [word for word, _ in words[1:3]] != ["pr", "checks"]:
        return False
    for index in range(3, len(words)):
        word, quoted = words[index]
        if word == "--watch" and not quoted \
                and (index == 3 or words[index - 1][0] not in _VALUE_FLAGS):
            return True
    return False


def _scan(segments, bodies: list[dict], pending: bool) -> bool:
    """Один проход по сегментам: sleep и gh считаются лишь в теле цикла.

    bodies — стек открытых тел (do без done): флаги ставятся всем открытым
    телам, вложенный цикл — тоже часть внешнего. pending — цикл открыт, но
    его do ещё не встретился. Незакрытое тело с sleep и gh тоже считается:
    подсказка в сторону лишнего срабатывания безопаснее молчания.
    """
    for words in segments:
        while words and not words[0][1] and words[0][0] in _LEAD_WORDS:
            head = words[0][0]
            if head in _LOOP_WORDS:
                pending = True
            elif head == "do" and pending:
                bodies.append({"sleep": False, "gh": False})
                pending = False
            words = words[1:]
        if not words:
            continue
        head, quoted = words[0]
        if head == "done" and not quoted:
            if bodies:
                body = bodies.pop()
                if body["gh"] and body["sleep"]:
                    return True
        elif head in ("bash", "sh") and not quoted and len(words) >= 3 \
                and words[1] == ("-c", False):
            if eats_budget(words[2][0]):
                return True
        elif head == "gh" and not quoted:
            if _is_watch(words):
                return True
            for body in bodies:
                body["gh"] = True
        elif head == "sleep" and not quoted:
            for body in bodies:
                body["sleep"] = True
    return any(body["gh"] and body["sleep"] for body in bodies)


def eats_budget(command: str) -> bool:
    """Только настоящие вызовы: кавычки и heredoc-ы с данными вырезаются до
    поиска; sleep и gh — в теле одного и того же цикла, --watch — отдельный
    аргумент самого gh."""
    segments = _segments(command)
    return segments is not None and _scan(segments, [], False)


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        if is_agy_payload(None):
            print(json.dumps({"decision": "allow"}))
        return 0
    parsed = normalize(payload)
    if is_agy_payload(payload):
        result = {"decision": "allow"}
        if parsed.shell and parsed.command and not parsed.malformed and eats_budget(parsed.command):
            result["reason"] = HINT
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if not parsed.shell or not parsed.command or parsed.malformed:
        return 0  # подсказка, не гейт: чужое событие и неразобранный вход молчат
    if eats_budget(parsed.command):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "additionalContext": HINT}},
                         ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        pass
