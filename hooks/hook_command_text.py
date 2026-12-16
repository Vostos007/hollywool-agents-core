#!/usr/bin/env python3
"""Общий разбор команды для PreToolUse-гейтов: где в строке КОМАНДА, а где ДАННЫЕ.

Зачем. Гейт, ищущий запретное имя в любом месте команды, не отличает вызов от
упоминания. 06.09 за один день это трижды остановило верную работу: `git commit`
внутри heredoc принят за коммит в зеркале `main`; имя агента в списке моделей внутри
регулярного выражения — за запуск агента; имя проверяющего в тексте комментария к PR
(`...воспроизвёл проверяющий (agy)`) — за headless-запуск. Каждый раз правка шла в
обход гейта, а обойдённый гейт не защищает ничего.

Наблюдение простое: в оболочке данные живут в кавычках и в теле heredoc, а команда —
снаружи. `strip_data` вырезает эти области, и гейт матчится по остатку.

Дыра, которую нельзя закрыть вырезанием: `bash -c '<команда>'`, `sh -c`, `eval` —
там кавычки содержат именно команду. Поэтому `command_text` возвращает ПОЛНУЮ строку,
когда в ней есть такой запуск: лучше ложный блок на редком `-c`, чем пропущенный
скрытый агент.
"""

from __future__ import annotations

import re

# Тело heredoc: от `<<EOF` / `<<'EOF'` / `<<-"EOF"` до строки-ограничителя.
_HEREDOC = re.compile(
    r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1.*?^\s*\2\s*$",
    re.DOTALL | re.MULTILINE,
)
# Кавычные области. Одинарные в оболочке не знают экранирования, двойные знают.
_SINGLE = re.compile(r"'[^']*'")
_DOUBLE = re.compile(r'"(?:\\.|[^"\\])*"')
# Запуски ОБОЛОЧКИ, где кавычки несут КОМАНДУ, а не данные. Интерпретаторы вроде
# `python3 -c` сюда не входят: их кавычки — исходник другого языка, и упоминание
# имени агента в строке кода запуском не является.
_EXEC_QUOTED = re.compile(r"(?:^|[;&|(]|\s)(?:eval\b|(?:ba|z|k)?sh\s+-c\b)")
_QUOTE = re.compile(r"['\"]")

# Слово-ограничитель heredoc-а после `<<`/`<<-`: как в оболочке, до пробела или
# метасимвола; кавычки и `\` внутри слова делают тело инертным (оболочка не
# подставляет в него переменные и командные подстановки).
_HEREDOC_WORD = re.compile(r"""(?:[^\s;&|<>()'"\\]|\\.|'[^']*'|"[^"]*")+""")
# Строка открытия ЖИВАЯ (heredoc реально попадает в интерпретатор), если ГДЕ-ЛИБО
# в ней — до `<<` или после ограничителя — встречается имя оболочки/`eval`/
# `source`/точка-source: `sudo bash <<'EOF'`, `bash -x <<'EOF'`,
# `cat <<'EOF' | sudo bash` — слово не обязано стоять первым или сразу за `|`,
# `sudo`/флаги/пробелы между ними не спасают (наряд ревьюера, второй круг PR #165,
# п.2). Ложный блок на «упомянутом соседним словом» приемлем — правка в сторону
# ложного блока, не в сторону обхода.
_HEREDOC_LIVE_SHELL_WORD = re.compile(r"(?<![\w.])(?:(?:ba|z|k)?sh|dash|eval|source)(?![\w])")
_HEREDOC_LIVE_DOT = re.compile(r"(?<![\w.])\.(?![\w.])")


def _heredoc_opener_is_live(pre: str, post: str) -> bool:
    text = pre + " " + post
    return bool(_HEREDOC_LIVE_SHELL_WORD.search(text) or _HEREDOC_LIVE_DOT.search(text))


# Разделители, после которых начинается новая команда. Обратная кавычка и `$(`
# сюда входят: `` `agy` `` и `$(agy)` — такие же запуски, как голый.
_SPLIT = re.compile(r"(?:\|\||&&|[;&|`(){}\n])")
# Префиксы, которые стоят ПЕРЕД командой и не являются ею: присваивания окружения
# (`FOO=1 agy`) и служебные слова (`if agy`, `time agy`, `xargs agy`). Без их
# снятия имя агента оказывается не первым словом сегмента и проходит мимо гейта
# (замечание ревьюера на PR #707).
_PREFIX = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*=\S*"
    r"|if|then|elif|else|do|while|until|time|exec|command|nohup|env|xargs|sudo|!)\s+"
)


def command_positions(text: str) -> str:
    """Привести текст к виду «каждая команда с начала строки».

    Гейты матчатся якорем `^` с `MULTILINE`, поэтому достаточно разложить строку
    по разделителям и снять префиксы — тогда одна и та же проверка ловит и голый
    запуск, и `VAR=1 …`, и `if …`, и подстановку команды.
    """
    out = []
    for segment in _SPLIT.split(text):
        segment = segment.lstrip().lstrip("$")
        previous = None
        while segment != previous:
            previous = segment
            segment = _PREFIX.sub("", segment).lstrip()
        out.append(segment)
    return "\n".join(out)


def strip_data(cmd: str) -> str:
    """Убрать из команды области, которые заведомо являются данными."""
    out = _HEREDOC.sub(" ", cmd)
    out = _SINGLE.sub(" '' ", out)
    out = _DOUBLE.sub(' "" ', out)
    return out


def _strip_inert_heredoc_bodies(cmd: str) -> str:
    """Вырезать тела ТОЛЬКО инертных heredoc-ов; при любом сомнении вернуть
    строку как есть (значит, режим exec и блок — безопасная сторона).

    Строки идут по порядку с состоянием кавычек, как их читает оболочка
    (третий круг PR #165: регулярка видела `<<'B'` там, где его нет). Открытие
    засчитывается инертным, только если: `<<` стоит вне кавычек (`echo "<<'B'"`
    не открытие) и не в комментарии; до него на строке нет `#` вне кавычек;
    ограничитель в кавычках; оно одно на строке; строка не кормит heredoc
    оболочке (`_heredoc_opener_is_live`); и строка сама не лежит в теле
    ДРУГОГО heredoc-а — тела всех heredoc-ов, с кавычками и без, пропускаются
    целиком (`bash <<EOF` / `cat <<'B'` / `EOF` — второе не открытие).
    Ограничитель тела сверяется точно, как в оболочке (`<<-` снимает табы);
    строка, похожая на ограничитель лишь после снятия пробелов, — сомнение.
    Строка открытия не вырезается никогда."""
    lines = cmd.split("\n")
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        n = len(line)
        openers = []  # (начало `<<`, конец слова, ограничитель, кандидат в инертные, `<<-`)
        hash_seen = False
        j = 0
        while j < n:
            c = line[j]
            if quote == "'":
                if c == "'":
                    quote = ""
                j += 1
            elif quote == '"':
                if c == "`" or line.startswith("$(", j):
                    return cmd  # вложенные кавычки внутри "..." — сомнение
                if c == '"':
                    quote = ""
                j += 2 if c == "\\" else 1
            elif c == "\\":
                if j == n - 1:
                    return cmd  # перенос строки вне кавычек — сомнение
                j += 2
            elif line.startswith("$'", j):
                return cmd  # ANSI-C кавычки со своими экранированиями — сомнение
            elif c in "'\"":
                quote = c
                j += 1
            elif c == "#":
                if j == 0 or line[j - 1] in " \t;&|()<>":
                    break  # комментарий до конца строки
                hash_seen = True
                j += 1
            elif line.startswith("<<<", j):
                j += 3  # here-string, не heredoc
            elif line.startswith("<<", j):
                k = j + 2
                dash = line.startswith("-", k)
                k += dash
                while k < n and line[k] in " \t":
                    k += 1
                m = _HEREDOC_WORD.match(line, k)
                delim = re.sub(r"['\"\\]", "", m.group(0)) if m else ""
                if not delim:
                    return cmd
                openers.append((j, m.end(), delim, delim != m.group(0) and not hash_seen, dash))
                j = m.end()
            else:
                j += 1
        out.append(line)
        i += 1
        if openers and quote:
            return cmd  # тело начнётся после кавычки через строки — сомнение
        for start, end, delim, candidate, dash in openers:
            body = i
            while i < len(lines) and (lines[i].lstrip("\t") if dash else lines[i]) != delim:
                if lines[i].strip() == delim:
                    return cmd  # ограничитель с пробелами: оболочка его не примет — сомнение
                i += 1
            if i == len(lines):
                return cmd  # тело без ограничителя — сомнение
            inert = (
                candidate
                and len(openers) == 1
                and not _heredoc_opener_is_live(line[:start], line[end:])
            )
            if not inert:
                out.extend(lines[body:i])
            out.append(lines[i])
            i += 1
    if quote:
        return cmd
    return "\n".join(out)


def command_text(cmd: str) -> str:
    """Строка, по которой гейту следует искать вызовы.

    Обычная команда — без данных. Строка с `bash -c`/`eval` — целиком, а кавычки
    в ней становятся разделителями: команда там начинается сразу за кавычкой, и
    без замены якорь «начало строки или разделитель» её не увидел бы.

    Признак «это `bash -c`/`eval`» ищется в СЫРОЙ строке — вырезание кавычек и
    heredoc-ов (`strip_data`) само по себе не разбор оболочки: одинарная
    кавычка внутри двойной (`"it's"`), heredoc без кавычек, кормящий команду
    оболочке (`bash <<EOF`), или команда на СТРОКЕ ОТКРЫТИЯ heredoc-а
    (`cat <<X; eval '...'`) — каждый ломает вырезание и прячет настоящий
    запуск (второй круг ревью PR #165, восемь обходов).

    Единственное узкое исключение — heredoc, чьё тело заведомо ДАННЫЕ: ограничитель
    в кавычках, строка открытия не кормит его оболочке и не шлёт по конвейеру в
    неё (`_strip_inert_heredoc_bodies`). Признак ищется в исходной строке И в
    строке с вырезанными телами таких heredoc-ов: если совпадение было ТОЛЬКО
    внутри инертного тела (наряд с фразой «(eval `unlazy.eval.yaml`)» и соседним
    «...pi больше не...»), второе совпадение исчезает и режим «вся строка —
    команда» не включается. Настоящий `bash -c '...'`/`eval ...` — что снаружи
    heredoc, что внутри heredoc-а, реально исполняемого оболочкой, — совпадение
    не теряет.
    """
    if _EXEC_QUOTED.search(cmd) and _EXEC_QUOTED.search(_strip_inert_heredoc_bodies(cmd)):
        raw = _QUOTE.sub(";", cmd)
    else:
        raw = strip_data(cmd)
    return command_positions(raw)
