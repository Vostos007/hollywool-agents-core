#!/usr/bin/env python3
"""PreToolUse(Bash) хук: защита файлов политики GUARD_POLICY.* в `.agent/artifacts`.

Запрет запуска LLM-агентов (headless `codex exec` / `claude -p`,
`orca terminal create --command <агент>`, `orca orchestration task-create|worker-start`)
снят 26.10.2026 по решению владельца: такие команды проходят без отказа.
Файл остаётся на месте: его регистрируют ~/.claude/settings.json и другие харнессы.

Политика защищена двумя слоями, отказывает любой из них:
  А. rewrites_policy — проверка из origin/main как есть (разбор оболочки, cd, realpath,
     cp/rsync/install/ln в защищённый каталог, sed -i, интерпретаторы с путём политики);
  Б. policy_write — сырой текст payload: имя GUARD_POLICY.* в каталоге artifacts рядом
     с писателем (в том числе по полному пути и после флагов) и каталог .agent/artifacts
     как аргумент писателя. Ловит то, что слой А не видит (вложенный -c, склейка кавычек).
Чтение (cat, rg, sha256sum) проходит. Правило про `orca terminal send|read` снято 28.10.2026 вместе с полосами. Payload, который не разобран или без команды, — отказ.
"""

import json
import os
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# Импорты держатся внутри main(): вынесенные наверх, они выглядят неиспользуемыми до
# первого чтения тела и однажды были вычищены автоформаттером — гейт молча стал
# no-op (падал с rc=1, а не 2, то есть пропускал всё).

MALFORMED_FIX = (
    "ЗАПРЕЩЕНО: payload хука не разобран, поэтому проверки защиты (файлы политики) "
    "выполнить нельзя и команда не выполняется. "
    "Поддерживаемые формы: Claude `Bash/command`, Codex `exec_command/cmd`, "
    "pi `bash/command`."
)
POLICY_FIX = (
    "ЗАПРЕЩЕНО (наряд l139-pi-guard-holes): GUARD_POLICY.json и GUARD_POLICY.sha256 "
    "в .agent/artifacts не пишет ни один агент; запись, rm, mv, перенаправление и tee "
    "в них запрещены. Нужна другая политика — спроси владельца."
)

# Инструменты правки файлов кладут ТЕКСТ ПАТЧА в поле команды и ничего не запускают
# (Codex `apply_patch`).
FILE_EDIT_TOOL_NAMES = frozenset({"apply_patch"})

WRITERS = (
    "rm", "mv", "tee", "sed", "dd", "truncate", "shred", "touch", "chmod", "chown",
    "python", "python3", "perl", "node", "ruby", "php", "awk", "bash", "sh", "zsh",
)
# Имя программы стоит после пробела/разделителя и может быть с путём: /bin/rm, /usr/bin/tee.
_CMD = r"(?:^|[\s;&|(`=])(?:\S*/)?"
_WRITER_RE = re.compile(
    _CMD + r"(?:" + "|".join(WRITERS) + r")(?![\w-])"
    r"|\b(?:sed|perl)\s+-\w*i"
    r"|>>?\|?\s*['\"]?\S*GUARD_POLICY"
)
# cp/rsync/install/ln пишут в ПОСЛЕДНИЙ аргумент (или в -t/--target-directory): отказ,
# если это файл политики или каталог artifacts; копия политики наружу — чтение.
_TARGET = r"\S*(?:GUARD_POLICY\.\w+|artifacts/?)"
_TARGET_WRITER_RE = re.compile(
    _CMD + r"(?:cp|rsync|install|ln)(?![\w-])[^\n;|&]*(?:"
    r"\s" + _TARGET + r"\s*(?:$|[;&|)\n])"
    r"|\s(?:-t\s*|--target-directory[=\s]\s*)" + _TARGET + r"(?:\s|$)"
    r")"
)
# Сам каталог .agent/artifacts как отдельный аргумент (`rm -rf .agent/artifacts`,
# `mv .agent/artifacts /tmp/x`): его удаление или перенос уносит и политику.
_DIR_ARG_RE = re.compile(r"(?:^|[\s;&|(`=])\S*\.agent/artifacts/?(?=$|[\s;&|)])")


# --- Слой А: проверка политики из origin/main, код main как есть (разбор оболочки, cd,
# realpath). Из неё удалён только запрет на запуск агентов. Слой Б (ниже) — проверка по
# сырому тексту; отказывает любой из двух, поэтому хук не слабее main по построению.
# Наряд l139-pi-guard-holes п.4: политику и отпечаток агент не пишет.
_POLICY_MARK = (".agent", "artifacts")
_POLICY_FILES = frozenset(("GUARD_POLICY.json", "GUARD_POLICY.sha256"))
_POLICY_WRITERS = frozenset(("rm", "mv", "tee", "dd", "truncate", "shred",
                             "touch", "chmod", "chown"))
_POLICY_TARGET_WRITERS = frozenset(("cp", "rsync", "install", "ln"))
_POLICY_REDIRECTS = frozenset((">", ">>", "&>", "&>>", ">|"))
_POLICY_SEPARATORS = frozenset(("&&", "||", ";", "|", "|&", "&", "(", ")"))
def _policy_path(token: str, cwd: str) -> bool:
    """Resolve lexical paths and match the protected artifact subtree."""
    if token.startswith(("-", "<", ">")):
        return False
    resolved = os.path.realpath(os.path.abspath(os.path.join(cwd, token)))
    parts = tuple(part for part in Path(resolved).parts if part != os.sep)
    for index in range(len(parts) - 1):
        if parts[index:index + 2] != _POLICY_MARK:
            continue
        tail = parts[index + 2:]
        if not tail or tail[0] in _POLICY_FILES:
            return True
    return False


def _command_position(words: list[str]) -> int:
    position = 0
    while position < len(words):
        token = words[position]
        if "=" in token and not token.startswith("-"):
            position += 1
        elif token in ("command", "exec", "nice", "nohup", "time"):
            position += 1
        elif token == "env":
            position += 1
            while position < len(words) and (words[position].startswith("-") or "=" in words[position]):
                if words[position] in ("-u", "--unset", "-C", "--chdir") and position + 1 < len(words):
                    position += 2
                else:
                    position += 1
        else:
            break
    return position


def rewrites_policy(command: str) -> bool:
    """Deny writes through common shell writers after lexical cwd/path resolution."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return False
    segments = []
    start = 0
    for index, token in enumerate(tokens):
        if token in _POLICY_SEPARATORS:
            if start < index:
                segments.append(tokens[start:index])
            start = index + 1
    if start < len(tokens):
        segments.append(tokens[start:])

    cwd = os.getcwd()
    for words in segments:
        position = _command_position(words)
        if position >= len(words):
            continue
        if any(token in _POLICY_REDIRECTS and index + 1 < len(words)
               and _policy_path(words[index + 1], cwd)
               for index, token in enumerate(words)):
            return True
        name = words[position].rsplit("/", 1)[-1]
        args = words[position + 1:]
        if name == "cd":
            target = next((arg for arg in args if not arg.startswith("-")), None)
            if target:
                cwd = os.path.abspath(os.path.join(cwd, target))
            continue
        paths = [(index, token) for index, token in enumerate(args)
                 if _policy_path(token, cwd) or
                 ("=" in token and _policy_path(token.split("=", 1)[1], cwd))]
        if not paths:
            continue
        if name in _POLICY_WRITERS:
            return True
        if name in _POLICY_TARGET_WRITERS:
            target = None
            for index, token in enumerate(args):
                if token in ("-t", "--target-directory") and index + 1 < len(args):
                    target = args[index + 1]
                elif token.startswith("--target-directory="):
                    target = token.split("=", 1)[1]
            positional = [token for token in args if not token.startswith("-")]
            if target and _policy_path(target, cwd):
                return True
            if positional:
                last = positional[-1]
                if _policy_path(last, cwd):
                    return True
                if os.path.isdir(os.path.join(cwd, last)) and any(
                        _policy_path(os.path.join(last, Path(source).name), cwd)
                        for _, source in paths):
                    return True
            if name == "ln" and any(_policy_path(token, cwd) for token in args):
                return True
        if name == "sed" and any(token.startswith(("-i", "--in-place")) for token in args):
            return True
        # Do not parse arbitrary interpreter programs; refuse an explicit protected path.
        if name in {"python", "python3", "node", "ruby", "perl", "bash", "sh"}:
            return True
    return False


def allow(payload=None) -> None:
    from tool_payload import is_agy_payload
    print(json.dumps({"decision": "allow"} if is_agy_payload(payload) else {}))
    sys.exit(0)


def deny(reason: str, payload=None) -> None:
    from tool_payload import format_pretool_deny
    response = format_pretool_deny(payload, reason)
    if response is not None:
        print(json.dumps(response, ensure_ascii=False))
        sys.exit(0)
    sys.stderr.write(reason)
    sys.exit(2)


def flatten(value) -> str:
    """Все строки payload (значения, элементы списков, вложенные словари) в один текст."""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ".join(flatten(item) for item in value)
    if isinstance(value, dict):
        return " ".join(flatten(item) for item in value.values())
    return ""


def policy_write(text: str) -> bool:
    # Кавычки и обратная косая разбивают имя (`GUARD_"POLICY".json`): ищем в очищенном.
    text = re.sub(r"['\"\\]", "", text)
    if _DIR_ARG_RE.search(text) and _WRITER_RE.search(text):
        return True
    if "GUARD_POLICY.json" not in text and "GUARD_POLICY.sha256" not in text:
        return False
    if _TARGET_WRITER_RE.search(text):
        return True
    # Защищён каталог .agent/artifacts; без него `rm GUARD_POLICY.json` — чужой файл.
    return "artifacts" in text and _WRITER_RE.search(text) is not None


# Слой Б читает сырой текст, поэтому принимал за запись команду аудита, где имя политики лишь
# упомянуто (`grep -n GUARD_POLICY .agent/artifacts/x | head`, BL-75e5868d). Пропуск узкий и
# закрытый: только если КАЖДЫЙ сегмент команды начинается с читающей программы без исполнения
# и записи, а во всей строке нет перенаправления вывода, подстановки, heredoc и перевода строки.
# Любой писатель, интерпретатор, xargs, eval и т.п. - вне списка и идёт в полную проверку.
READ_ONLY_HEADS = frozenset((
    "grep", "egrep", "fgrep", "rg", "cat", "echo", "ls", "head", "tail",
    "wc", "sha256sum", "md5sum", "stat", "cmp", "true", "pwd",
))  # find, sort, awk, sed, xargs, env, less, printf (-v меняет кеш команд bash), diff (-l/--paginate
# запускает pr), test и `[` (`-v 'a[expr]'` считает арифметику с побочным эффектом) сюда не входят
_READ_ONLY_BAD_RE = re.compile(r"[<>`\n\r$\\]")

# Белый список флагов (круг 3 Codex: чёрный список обходили трижды). Слова сверяются в
# РАСКАВЫЧЕННОМ виде; любой флаг вне списка - пропуска нет. Короткие флаги можно склеивать
# только из разрешённых букв; буквы из "value" берут значение (остаток кластера или след. слово).
_NUM_RE = re.compile(r"[+-]?\d+")
_FLAG_SPECS = {
    # (разрешённые короткие буквы, буквы со значением, длинные без значения, длинные со значением)
    "grep": ("niclLFEwxvhHoqsrRe", "e", frozenset(("--color=never",)), ()),
    "rg": ("niclFwxvoSsHNeg", "eg",
           frozenset(("--files", "--hidden", "--no-ignore", "--fixed-strings", "--line-number",
                      "--ignore-case", "--count", "--files-with-matches")), ("--glob",)),
    "cat": ("nAvetss", "", frozenset(), ()),
    "wc": ("lcwm", "", frozenset(), ()),
    "ls": ("lahA1Rtrd", "", frozenset(), ()),
    "stat": ("cL", "c", frozenset(), ()),
    "cmp": ("s", "", frozenset(), ()),
    "echo": ("n", "", frozenset(), ()),
    "sha256sum": ("", "", frozenset(), ()),
    "md5sum": ("", "", frozenset(), ()),
    "pwd": ("", "", frozenset(), ()),
    "true": ("", "", frozenset(), ()),
}
_FLAG_SPECS["egrep"] = _FLAG_SPECS["fgrep"] = _FLAG_SPECS["grep"]
# Значение флага - не флаг: число для head/tail проверяется отдельно.
_COUNT_HEADS = frozenset(("head", "tail"))

# Слова, меняющие среду bash или подмешивающие окружение: пропуска нет, даже если голова из списка.
# Ищутся в раскавыченных словах: `BASH_''CMDS` в исходной строке маркера не содержит.
_ENV_TAMPER_MARKERS = ("BASH_CMDS", "BASH_ENV", "BASH_ALIASES", "ENV=")


def _flags_allowed(head: str, args) -> bool:
    """Все слова после имени программы: флаги только из белого списка своей программы."""
    if head in _COUNT_HEADS:
        shorts, valued, longs, longvals = "nc", "nc", frozenset(), ()
    else:
        shorts, valued, longs, longvals = _FLAG_SPECS[head]
    i = 0
    while i < len(args):
        word = args[i]
        i += 1
        if word == "--":
            return True  # дальше только позиционные слова
        if not word.startswith("-") or word == "-":
            continue
        if word.startswith("--"):
            if word in longs:
                continue
            name, eq, _ = word.partition("=")
            if name in longvals:
                if not eq:
                    if i >= len(args):
                        return False
                    i += 1
                continue
            return False
        body = word[1:]
        if head in _COUNT_HEADS and _NUM_RE.fullmatch(body):
            continue  # -NUM
        for pos, letter in enumerate(body):
            if letter not in shorts:
                return False
            if letter in valued:
                rest = body[pos + 1:]
                if rest:
                    if head in _COUNT_HEADS and not _NUM_RE.fullmatch(rest):
                        return False
                elif i >= len(args):
                    return False
                else:
                    if head in _COUNT_HEADS and not _NUM_RE.fullmatch(args[i]):
                        return False
                    i += 1
                break
    return True


def _read_only_words(command: str):
    """Слова команды по сегментам: (раскавыченный_текст, было_ли_в_слове_кавычек).

    Закрытый разбор: незакрытая кавычка, одиночный `&`, `|&`, `;;`, скобки и группы - None
    (пропуска нет). Разделители сегментов - только `;`, `&&`, `||`, `|` вне кавычек.
    """
    segments, words = [], []
    text, quoted, inword, i, n = "", False, False, 0, len(command)

    def end_word():
        nonlocal text, quoted, inword
        if inword:
            words.append((text, quoted))
        text, quoted, inword = "", False, False

    def end_segment():
        nonlocal words
        if not words:
            return False
        segments.append(words)
        words = []
        return True

    while i < n:
        ch = command[i]
        if ch in "'\"":
            j = command.find(ch, i + 1)
            if j < 0:
                return None
            text += command[i + 1:j]
            quoted = inword = True
            i = j + 1
            continue
        if ch in " \t":
            end_word()
        elif ch in ";&|":
            end_word()
            run = ch
            while i + len(run) < n and command[i + len(run)] == ch:
                run += ch
            if run not in (";", "&&", "||", "|"):
                return None
            if not end_segment():
                return None
            i += len(run)
            continue
        elif ch in "(){}*?[":
            return None
        else:
            text += ch
            inword = True
        i += 1
    end_word()
    if not end_segment():
        return None
    return segments


def is_pure_read_only(command: str) -> bool:
    """Пропуск только для строки, где всё однозначно: fail-closed на любой неясности."""
    if _READ_ONLY_BAD_RE.search(command):
        return False
    try:
        shlex.split(command, posix=True)
    except ValueError:
        return False
    segments = _read_only_words(command)
    if not segments:
        return False
    if any(m in command for m in _ENV_TAMPER_MARKERS):
        return False
    for words in segments:
        head, head_quoted = words[0]
        # Имя программы - голое слово из списка: `'rm'`, `r"m"` и пути - в полную проверку.
        if head_quoted or head not in READ_ONLY_HEADS:
            return False
        # Конфиг ripgrep добавляет произвольные опции (в т.ч. --pre): только имя, не значение.
        if head == "rg" and "RIPGREP_CONFIG_PATH" in os.environ:
            return False
        texts = [text for text, _ in words[1:]]
        if any(m in text for text in texts for m in _ENV_TAMPER_MARKERS):
            return False
        if not _flags_allowed(head, texts):
            return False
    return True


def list_commands_to_text(payload):
    """Команда списком строк -> строка (для нормализатора); остальное без изменений."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    for container in (out, *(out.get(k) for k in ("tool_input", "toolInput", "input", "args"))):
        if not isinstance(container, dict):
            continue
        for key in ("command", "cmd", "CommandLine", "command_line"):
            value = container.get(key)
            if isinstance(value, list) and value and all(isinstance(x, str) for x in value):
                container[key] = " ".join(value)
    return out


def main() -> None:
    from tool_payload import _tool_name, normalize

    try:
        payload = json.loads(sys.stdin.read())
    except Exception:
        deny(MALFORMED_FIX)

    tool = _tool_name(payload) if isinstance(payload, dict) else None
    if tool is not None and tool.split(".")[-1].lower() in FILE_EDIT_TOOL_NAMES:
        containers = ("tool_input", "toolInput", "input", "args")
        call = payload.get("toolCall")
        if isinstance(call, dict):
            valid = isinstance(call.get("args"), dict) and bool(call["args"])
        else:
            valid = (not any(key in payload and not isinstance(payload[key], dict) for key in containers)
                     and any(isinstance(payload.get(key), dict) and payload[key] for key in containers))
        if not valid:
            deny(MALFORMED_FIX, payload)
        allow(payload)

    normalized = normalize(list_commands_to_text(payload))
    if normalized.command is None:
        if normalized.malformed:
            deny(MALFORMED_FIX, payload)
        allow(payload)

    text = flatten(payload)
    if rewrites_policy(normalized.command) or (
            not is_pure_read_only(normalized.command) and policy_write(text)):
        deny(POLICY_FIX, payload)

    allow(payload)


if __name__ == "__main__":
    main()
