#!/usr/bin/env python3
"""PreToolUse(Bash) хук: защита GUARD_POLICY.* и запрет сторонних агентных сессий.

Решение владельца 21.12.2026 (отменяет снятие запрета 26.10.2026): оркестраторы и
воркеры не запускают сторонние агентные сессии и Orca-воркеров через Bash в обход
канона (прямые вызовы `claude`, `codex`, `agy`, `antigravity`, `opencode`, `pi`,
`gemini`, `kimi`, `grok`, `cursor-agent`, `orca orchestration task-create|worker-start`,
`orca agent launch|create|start|spawn`, `orca chat create|new|start|launch`,
`orca terminal create|split` с агентной командой или непрозрачной подстановкой).
Штатный путь: `hw-run` через Курьера плагина `hw-run-job`, встроенный субагент
для чтения/поиска, `horcachat` для передачи чата. Разрешённые команды связи и
инспекции (`orca orchestration reply|ask|worker-done|worker-list`, `orca chat rename`,
`orca agent list|send`, `hw-peers send`, `horcachat`, `hw-run`, неагентные панели,
упоминания в кавычках/heredoc/комментариях) проходят без отказа.
Программа для Python в heredoc — не команды оболочки: отказ, только если она сама
запускает агента (#1117). Это не замок: имя, собранное из частей, проходит.

Политика GUARD_POLICY.* в `.agent/artifacts` защищена двумя слоями, отказывает любой:
  А. rewrites_policy — разбор оболочки, cd, realpath, cp/rsync/install/ln, sed -i,
     интерпретаторы с путём политики;
  Б. policy_write — сырой текст payload (вложенный -c, склейка кавычек).
Чтение (cat, rg, sha256sum) проходит. Payload, который не разобран или без команды, — отказ.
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
STRAY_AGENT_FIX = (
    "ЗАПРЕЩЕНО (решение владельца 21.12.2026): прямой запуск сторонних агентных "
    "сессий и Orca-воркеров через Bash запрещён. Для реализации и ревью используй "
    "`hw-run` через Курьера плагина `hw-run-job`; для чтения/поиска — встроенного "
    "субагента; для передачи чата — `horcachat`."
)

# Имена исполняемых файлов агентных CLI. Запрещены в позиции команды (включая
# абсолютные пути, обёртки env/sudo/timeout/nice/lane_scope.sh, bash -c и eval).
AGENT_EXECUTABLES = frozenset({
    "claude",
    "codex",
    "agy",
    "antigravity",
    "opencode",
    "opencode2",
    "pi",
    "gemini",
    "kimi",
    "grok",
    "cursor-agent",
})
# Hermes — и агент, и служба (gateway, config): запрещены только его сессии. Платный API мимо hw-run
# шёл бы мимо потолка расхода (#1124).
_HERMES_INFO = ("-h", "--help", "--version", "-V")
_HERMES_VALUE = ("-m", "--model", "--provider", "--reasoning", "-t", "--toolsets", "-s", "--skills",
                 "--usage-file", "--in", "-p", "--profile")  # ключ со значением: оно не подкоманда
_HERMES_QUESTION = ("-q", "--query", "-z", "--oneshot")
_HERMES_CHAT_VALUE = ("-r", "--resume", "--query-file", "--image", "--max-turns", "--run-budget", "--source")
_HERMES_SERVICE = frozenset(
    "approvals auth backup bundles checkpoints completion config cron curator dashboard debug doctor dump "
    "fallback gateway hooks import insights login logout logs mcp memory migrate model monitoring pairing pause "
    "plugins profile secrets security sessions setup skills skin slack status sync tools uninstall update "
    "verify version webhook whatsapp".split())
# Имена для грубого поиска в тексте, который разбор не осилил: один список на все проверки.
_AGENT_NAMES_RE = "|".join(sorted((re.escape(name) for name in AGENT_EXECUTABLES | {"hermes"}), key=len, reverse=True))
_ORCA_EXECUTABLES = frozenset({"orca", "orca-ide", "orca-dev"})
_ORCA_GLOBAL_VAL_FLAGS = frozenset({
    "--environment", "--pairing-code", "--host", "--cwd", "--config", "--socket",
})
_ORCA_FORBIDDEN_ACTIONS = {
    "orchestration": frozenset({"task-create", "worker-start"}),
    "agent": frozenset({"launch", "create", "start", "spawn"}),
    "chat": frozenset({"create", "new", "start", "launch"}),
    "terminal": frozenset({"spawn"}),
}
_SHELL_WRAPPERS_NO_VAL = frozenset({
    "command", "exec", "nice", "nohup", "time", "sudo", "xargs", "busybox",
    "if", "then", "elif", "else", "do", "while", "until", "!",
})
_WRAPPER_SCRIPTS = frozenset({"lane_scope.sh"})
_SHELL_INTERPRETERS = frozenset({
    "sh", "bash", "zsh", "ksh", "dash", "ash", "fish", "mksh", "yash", "csh", "tcsh",
})
_OPAQUE_SUBST_RE = re.compile(r"\$\(|`")
_REDIR_ONLY_RE = re.compile(r"^(?:[0-9]+)?(?:<<<|<<-?|<>|>>|>&|<&|>\||[<>])|^&>>?$")
_REDIR_WITH_TARGET_RE = re.compile(r"^(?:[0-9]+)?(?:<<<|<<-?|<>|>>|>&|<&|>\||[<>]).+|^&>>?.+")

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


def _exec_head_index(words: list[str]) -> int:
    """Индекс реальной программы в сегменте после присваиваний и обёрток."""
    pos = 0
    n = len(words)
    while pos < n:
        tok = words[pos]
        if "=" in tok and not tok.startswith("-"):
            pos += 1
            continue
        if _REDIR_ONLY_RE.fullmatch(tok):
            pos = min(pos + 2, n)
            continue
        if _REDIR_WITH_TARGET_RE.fullmatch(tok):
            pos += 1
            continue
        base = os.path.basename(tok.strip("'\"();{}\\").rstrip("/"))
        if base in _WRAPPER_SCRIPTS:
            pos += 1
            continue
        if base == "command":
            # `command -v` / `command -V` — запрос пути, а не запуск программы.
            j = pos + 1
            query_mode = False
            while j < n and words[j].startswith("-") and words[j] != "--":
                if "v" in words[j][1:] or "V" in words[j][1:]:
                    query_mode = True
                j += 1
            if query_mode:
                return pos
            if j < n and words[j] == "--":
                j += 1
            pos = j
            continue
        if base == "env":
            pos += 1
            while pos < n and (words[pos].startswith("-") or "=" in words[pos]):
                if words[pos] in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string") and pos + 1 < n:
                    pos += 2
                else:
                    pos += 1
            continue
        if base == "sudo":
            pos += 1
            while pos < n and words[pos].startswith("-"):
                if words[pos] in ("-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U") and pos + 1 < n:
                    pos += 2
                else:
                    pos += 1
            continue
        if base == "timeout":
            pos += 1
            while pos < n and words[pos].startswith("-"):
                if words[pos] in ("-k", "-s", "--kill-after", "--signal") and pos + 1 < n:
                    pos += 2
                else:
                    pos += 1
            if pos < n:
                pos += 1  # duration
            continue
        if base == "nice":
            pos += 1
            while pos < n and words[pos].startswith("-"):
                if words[pos] in ("-n", "--adjustment") and pos + 1 < n:
                    pos += 2
                else:
                    pos += 1
            continue
        if base == "hw-secrets" and "--" in words[pos + 1:]:  # hw-secrets run … -- команда
            pos = words.index("--", pos + 1) + 1
            continue
        if base in _SHELL_WRAPPERS_NO_VAL:
            pos += 1
            while pos < n and base in ("exec", "xargs") and words[pos].startswith("-"):
                pos += 1
            continue
        break
    return pos


_ANSI_C_SIMPLE = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f",
    "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}


def _decode_ansi_c_escape(text: str, pos: int) -> tuple[str, int]:
    """Декодировать одну escape-последовательность внутри Bash `$'...'` начиная с позиции `\\`."""
    n = len(text)
    if pos + 1 >= n:
        return "\\", n
    c = text[pos + 1]
    if c in _ANSI_C_SIMPLE:
        return _ANSI_C_SIMPLE[c], pos + 2
    if c == "c" and pos + 2 < n:
        ctrl = text[pos + 2]
        if ctrl == "\\" and pos + 3 < n and text[pos + 3] == "\\":
            return "\x1c", pos + 4
        code = ord(ctrl)
        if 0x61 <= code <= 0x7A:
            code -= 0x20
        return chr(0x7F if ctrl == "?" else (code ^ 0x40) & 0x7F), pos + 3
    if c in "01234567":
        j = pos + 1
        while j < n and j < pos + 4 and text[j] in "01234567":
            j += 1
        return chr(int(text[pos + 1:j], 8) & 0xFF), j
    if c in ("x", "u", "U"):
        max_len = 2 if c == "x" else (4 if c == "u" else 8)
        j = pos + 2
        while j < n and j < pos + 2 + max_len and text[j] in "0123456789abcdefABCDEF":
            j += 1
        if j > pos + 2:
            code = int(text[pos + 2:j], 16)
            if 0 <= code <= 0x10FFFF:
                return chr(code), j
    return "\\" + c, pos + 2


def _consume_ansi_c_quote(text: str, start: int) -> tuple[str, int] | None:
    """Разобрать Bash ANSI-C литерал `$'...'`, начиная с позиции `$`.
    Фаза 1 находит закрывающую `'` (как лексер Bash), фаза 2 декодирует escape-последовательности
    с усечением по NUL. Возвращает `(decoded, next_pos)` или None при незакрытой кавычке."""
    n = len(text)
    raw_start = start + 2
    j = raw_start
    while j < n and text[j] != "'":
        j += 2 if text[j] == "\\" and j + 1 < n else 1
    if j >= n:
        return None
    raw = text[raw_start:j]
    out: list[str] = []
    seen_nul = False
    k = 0
    while k < len(raw):
        if raw[k] == "\\" and k + 1 < len(raw):
            decoded, k = _decode_ansi_c_escape(raw, k)
            if decoded == "\x00":
                seen_nul = True
            elif not seen_nul:
                out.append(decoded)
        else:
            if not seen_nul:
                out.append(raw[k])
            k += 1
    return "".join(out), j + 1


def _extract_dollar_subst(text: str, start: int, _depth: int = 0) -> tuple[str, int] | None:
    """Извлечь тело `$(...)`, начиная с позиции `$`. None при незакрытой скобке."""
    if _depth >= 16:
        return None
    i = start + 2
    n = len(text)
    depth = 1
    quote = ""
    in_word = False
    word_quoted = False
    at_cmd_pos = True
    cmd_prefix = ""
    word_buf: list[str] = []
    # Стек активных конструкций `case <word> in [ ( ] <pat> [ | <pat> ] ) <body> ;; ... esac`:
    # состояния: "word" (ждём субъект), "in" (ждём `in`), "pattern_start" (сразу после
    # `in` или `;;`/`;&`/`;;&` — здесь `esac` закрывает `case`, а `(` или слово переводят в
    # "pattern_mid"), "pattern_mid" (внутри шаблона до `)`), "body" (тело ветки).
    case_stack: list[str] = []

    def finish_word() -> None:
        nonlocal in_word, word_quoted, at_cmd_pos, cmd_prefix
        if not in_word:
            return
        w = "".join(word_buf)
        quoted = word_quoted
        word_buf.clear()
        in_word = False
        word_quoted = False
        if case_stack:
            st = case_stack[-1]
            if st == "word":
                case_stack[-1] = "in"
                at_cmd_pos = False
                cmd_prefix = ""
                return
            if st == "in":
                if not quoted and w == "in":
                    case_stack[-1] = "pattern_start"
                at_cmd_pos = False
                cmd_prefix = ""
                return
            if st == "pattern_start":
                if not quoted and w == "esac":
                    case_stack.pop()
                else:
                    case_stack[-1] = "pattern_mid"
                at_cmd_pos = False
                cmd_prefix = ""
                return
            if st == "pattern_mid":
                at_cmd_pos = False
                cmd_prefix = ""
                return
        if not quoted and at_cmd_pos:
            if w == "case":
                case_stack.append("word")
                at_cmd_pos = False
                cmd_prefix = ""
                return
            if w == "esac" and case_stack:
                case_stack.pop()
                at_cmd_pos = False
                cmd_prefix = ""
                return
            if w == "time":
                at_cmd_pos = True
                cmd_prefix = "time"
                return
            if w == "coproc":
                at_cmd_pos = True
                cmd_prefix = "coproc"
                return
            if cmd_prefix == "time" and w == "-p":
                at_cmd_pos = True
                cmd_prefix = ""
                return
            if w in ("if", "then", "do", "else", "elif", "while", "until", "!", "{"):
                at_cmd_pos = True
                cmd_prefix = ""
                return
        if at_cmd_pos and cmd_prefix == "coproc" and w.isidentifier():
            at_cmd_pos = True
            cmd_prefix = ""
            return
        at_cmd_pos = False
        cmd_prefix = ""

    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                word_buf.append(ch)
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                word_buf.append(text[i + 1])
                i += 2
                continue
            if text.startswith("$(", i):
                ext = _extract_dollar_subst(text, i, _depth + 1)
                if ext is None:
                    return None
                _, i = ext
                continue
            if ch == '"':
                quote = ""
            else:
                word_buf.append(ch)
            i += 1
        else:
            if ch == "\\" and i + 1 < n:
                if text[i + 1] == "\n":
                    i += 2
                    continue
                in_word = True
                word_quoted = True
                word_buf.append(text[i + 1])
                i += 2
                continue
            if ch == "#" and not in_word:
                nl = text.find("\n", i)
                if nl < 0:
                    return None
                i = nl + 1
                in_word = False
                at_cmd_pos = True
                continue
            if text.startswith("$(", i):
                ext = _extract_dollar_subst(text, i, _depth + 1)
                if ext is None:
                    return None
                _, i = ext
                in_word = True
                continue
            if text.startswith("$'", i):
                parsed = _consume_ansi_c_quote(text, i)
                if parsed is None:
                    return None
                decoded, i = parsed
                in_word = True
                word_quoted = True
                word_buf.append(decoded)
                continue
            if text.startswith('$"', i):
                quote = '"'
                in_word = True
                word_quoted = True
                i += 2
                continue
            if ch in "'\"":
                quote = ch
                in_word = True
                word_quoted = True
                i += 1
            elif ch == ";" and i + 1 < n and text[i + 1] in ";&":
                finish_word()
                step = 3 if text[i:i + 3] == ";;&" else 2
                if case_stack and case_stack[-1] == "body":
                    case_stack[-1] = "pattern_start"
                    at_cmd_pos = False
                else:
                    at_cmd_pos = True
                i += step
            elif ch == "(":
                finish_word()
                if case_stack and case_stack[-1] in ("pattern_start", "pattern_mid"):
                    case_stack[-1] = "pattern_mid"
                else:
                    depth += 1
                    at_cmd_pos = True
                i += 1
            elif ch == ")":
                finish_word()
                if case_stack and case_stack[-1] in ("pattern_start", "pattern_mid"):
                    case_stack[-1] = "body"
                    at_cmd_pos = True
                    i += 1
                    continue
                depth -= 1
                if depth == 0:
                    return text[start + 2:i], i + 1
                i += 1
            elif ch in " \t\r":
                finish_word()
                i += 1
            elif ch in "\n;&|":
                finish_word()
                if not (case_stack and case_stack[-1] in ("pattern_start", "pattern_mid")):
                    at_cmd_pos = True
                i += 1
            else:
                in_word = True
                word_buf.append(ch)
                i += 1
    return None


_BRACE_CMD_PREFIX_KW = frozenset((
    "if", "then", "elif", "else", "do", "while", "until", "!", "time", "coproc",
))


def _at_brace_cmd_pos(words: list[str], words_quoted: list[bool]) -> bool:
    """True, если текущая позиция в сегменте допускает зарезервированное `{`/`}`."""
    idx = 0
    while idx < len(words):
        if words_quoted[idx]:
            return False
        w = words[idx]
        if w == "time":
            if idx + 1 < len(words) and not words_quoted[idx + 1] and words[idx + 1] == "-p":
                idx += 2
            else:
                idx += 1
        elif w == "coproc":
            if (
                idx + 1 < len(words)
                and words[idx + 1].isidentifier()
                and (words_quoted[idx + 1] or words[idx + 1] not in _BRACE_CMD_PREFIX_KW)
            ):
                idx += 2
            else:
                idx += 1
        elif w in _BRACE_CMD_PREFIX_KW:
            idx += 1
        else:
            return False
    return True


class _Quoted(str):
    """Слово, где были кавычки или `\\`: `'>x'` — аргумент, а не перенаправление."""

    splits = False  # вне кавычек есть символ из _SPLITTING или в двойных — `$@`
    near_cr = False  # рядом CR или слитно `<(`: для bash граница слова не здесь


_SPLITTING = "$`*?[{"  # подстановка, шаблон имён и {a,b}: bash может сделать из слова несколько


def _splits(word: str) -> bool:
    if not isinstance(word, _Quoted):
        return any(ch in word for ch in _SPLITTING)
    return word.splits


def _tokenize_shell(command: str) -> tuple[list[tuple[list[str], bool]], list[str]] | None:
    """POSIX-подобный разбор: сегменты `(words, piped_from_prev)` и подстановки.

    Возвращает None при синтаксической ошибке (незакрытая кавычка/подстановка) —
    вызывающий обязан трактовать None как fail-closed отказ.
    """
    segments: list[tuple[list[str], bool]] = []
    substitutions: list[str] = []
    words: list[str] = []
    words_quoted: list[bool] = []
    buf: list[str] = []
    in_word = False
    word_quoted = False
    word_splits = False
    near_cr = False
    in_dbl_bracket = False
    piped = False
    i = 0
    n = len(command)

    def end_word() -> None:
        nonlocal in_word, word_quoted, word_splits, near_cr, in_dbl_bracket
        if in_word:
            tok = "".join(buf)
            if word_quoted or near_cr:
                tok = _Quoted(tok)
                tok.splits, tok.near_cr = word_splits or near_cr, near_cr
            near_cr = False
            words.append(tok)
            words_quoted.append(word_quoted)
            if not word_quoted:
                if tok == "[[":
                    in_dbl_bracket = True
                elif tok == "]]":
                    in_dbl_bracket = False
            buf.clear()
            in_word = False
            word_quoted = False
            word_splits = False

    def end_segment(next_piped: bool = False) -> None:
        nonlocal piped, in_dbl_bracket, near_cr
        end_word()
        near_cr = False
        if words:
            segments.append((list(words), piped))
            words.clear()
            words_quoted.clear()
        in_dbl_bracket = False
        piped = next_piped

    while i < n:
        ch = command[i]
        if ch in "<>&":  # `\` с переводом строки bash убирает и внутри оператора: `<\⏎(` — это `<(`
            while joined := re.compile(r"[<>&|-]+(?=(?:\\\n)+)").match(command, i):
                command = command[:joined.end()] + command[joined.end() + 2:]
            n = len(command)
        if ch in " \t\r":
            near_cr = near_cr or ch == "\r"  # для bash CR — часть слова: границы соседних слов не здесь
            end_word()  # слово забирает отметку; одинокий CR (`-m \r -q`) помечает следующее слово
            near_cr = near_cr or ch == "\r"
            i += 1
            continue
        if ch == "#" and not in_word:
            nl = command.find("\n", i)
            if nl < 0:
                break
            i = nl
            continue
        if ch == "\n":
            # Перевод строки после `|` продолжает конвейер в Bash — не сбрасываем piped.
            if words or in_word:
                end_segment(False)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if command[i + 1] == "\n":
                i += 2
                continue
            buf.append(command[i + 1])
            in_word = True
            word_quoted = True
            i += 2
            continue
        if ch == "\\" and i + 1 == n:
            return None
        if command.startswith("$'", i):
            parsed = _consume_ansi_c_quote(command, i)
            if parsed is None:
                return None
            decoded, i = parsed
            buf.append(decoded)
            in_word = True
            word_quoted = True
            continue
        if ch == "'":
            j = command.find("'", i + 1)
            if j < 0:
                return None
            buf.append(command[i + 1:j])
            in_word = True
            word_quoted = True
            i = j + 1
            continue
        if ch == '"':
            j = i + 1
            closed = False
            while j < n:
                c = command[j]
                if c == "\\" and j + 1 < n:
                    if command[j + 1] in '$`"\\':
                        buf.append(command[j + 1])
                    elif command[j + 1] != "\n":  # перед прочими знаками косая в "…" остаётся
                        buf.append(command[j:j + 2])
                    j += 2
                    continue
                if re.compile(r"\$(?:\\\n)*(?:@|\{[^}]*@)").match(command, j):
                    word_splits = True  # "$@" и "${a[@]}" — несколько слов и в кавычках
                if c == '"':
                    closed = True
                    j += 1
                    break
                if command.startswith("$(", j):
                    ext = _extract_dollar_subst(command, j)
                    if ext is None:
                        return None
                    inner, j = ext
                    substitutions.append(inner)
                    buf.append("$(" + inner + ")")
                    continue
                if c == "`":
                    k = j + 1
                    found = False
                    inner_chars: list[str] = []
                    while k < n:
                        if command[k] == "\\" and k + 1 < n:
                            inner_chars.append(command[k + 1])
                            k += 2
                            continue
                        if command[k] == "`":
                            found = True
                            k += 1
                            break
                        inner_chars.append(command[k])
                        k += 1
                    if not found:
                        return None
                    inner = "".join(inner_chars)
                    substitutions.append(inner)
                    buf.append("`" + inner + "`")
                    j = k
                    continue
                buf.append(c)
                j += 1
            if not closed:
                return None
            in_word = True
            word_quoted = True
            i = j
            continue
        if ch in _SPLITTING:
            word_splits = True
        if command.startswith("$(", i):
            ext = _extract_dollar_subst(command, i)
            if ext is None:
                return None
            inner, i = ext
            substitutions.append(inner)
            buf.append("$(" + inner + ")")
            in_word = True
            continue
        if ch == "`":
            k = i + 1
            found = False
            inner_chars = []
            while k < n:
                if command[k] == "\\" and k + 1 < n:
                    inner_chars.append(command[k + 1])
                    k += 2
                    continue
                if command[k] == "`":
                    found = True
                    k += 1
                    break
                inner_chars.append(command[k])
                k += 1
            if not found:
                return None
            inner = "".join(inner_chars)
            substitutions.append(inner)
            buf.append("`" + inner + "`")
            in_word = True
            i = k
            continue
        if ch == "&" and i + 1 < n and command[i + 1] == ">":
            end_word()
            step = 3 if (i + 2 < n and command[i + 2] == ">") else 2
            words.append(command[i:i + step])
            words_quoted.append(False)
            i += step
            continue
        if ch in "<>":
            if in_word and command.startswith("(", i + 1):
                near_cr = True  # `status>(cat)`: для bash это одно слово `status/dev/fd/63`
            if in_word and not word_quoted and buf and re.fullmatch("[0-9]+", "".join(buf)):
                fd_prefix = "".join(buf)
                buf.clear()
                in_word = False
                word_quoted = False
            else:
                end_word()
                fd_prefix = ""
            if command.startswith("<<<", i) or command.startswith("<<-", i):
                op = command[i:i + 3]
            elif i + 1 < n and command[i:i + 2] in ("<<", ">>", "<>", ">&", "<&", ">|"):
                op = command[i:i + 2]
            else:
                op = ch
            words.append(fd_prefix + op)
            words_quoted.append(False)
            i += len(op)
            continue
        if ch in ";&|()":
            is_brace_sep = False
        elif ch in "{}" and not in_word and _at_brace_cmd_pos(words, words_quoted):
            k = i + 1
            while command.startswith("\\\n", k):
                k += 2
            is_brace_sep = k == n or command[k] in " \t\n;&|()<>"
        else:
            is_brace_sep = False
        if ch in ";&|()" or is_brace_sep:
            if in_dbl_bracket:
                if ch in "()":
                    end_word()
                    words.append(ch)
                    words_quoted.append(False)
                    i += 1
                    continue
                if ch in "&|" and i + 1 < n and command[i + 1] == ch:
                    end_word()
                    words.append(ch + ch)
                    words_quoted.append(False)
                    i += 2
                    continue
            if ch == "|":
                if i + 1 < n and command[i + 1] == "|":
                    end_segment(False)
                    i += 2
                elif i + 1 < n and command[i + 1] == "&":
                    end_segment(True)
                    i += 2
                else:
                    end_segment(True)
                    i += 1
                continue
            if ch in ";&" and i + 1 < n and command[i + 1] == ch:
                end_segment(False)
                i += 2
                continue
            end_segment(False)
            i += 1
            continue
        buf.append(ch)
        in_word = True
        i += 1

    end_segment(False)
    return segments, substitutions


def _shell_c_payloads(words: list[str], pos: int) -> list[str]:
    """Извлечь аргументы -c/-lc/-ec у sh/bash/zsh/ksh/dash, аргументы eval и -S у env."""
    out: list[str] = []
    if pos < len(words):
        head = os.path.basename(words[pos].strip("'\"();{}\\").rstrip("/"))
        if head == "eval" and pos + 1 < len(words):
            out.append(" ".join(words[pos + 1:]))
        elif head in _SHELL_INTERPRETERS:
            i = pos + 1
            seen_c = False
            while i < len(words):
                tok = words[i]
                if tok == "--":
                    if seen_c and i + 1 < len(words):
                        out.append(words[i + 1])
                    break
                if tok.startswith("--command="):
                    out.append(tok.split("=", 1)[1])
                    break
                if tok == "--command":
                    if i + 1 < len(words):
                        out.append(words[i + 1])
                    break
                if tok in ("-o", "+o", "-O", "+O") and i + 1 < len(words):
                    i += 2
                    continue
                if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
                    seen_c = True
                    i += 1
                    continue
                if tok.startswith("-") or tok.startswith("+"):
                    i += 1
                    continue
                if seen_c:
                    out.append(tok)
                break
    for idx in range(min(pos, len(words))):
        if words[idx] in ("-S", "--split-string") and idx + 1 < len(words):
            out.append(words[idx + 1])
        elif words[idx].startswith("--split-string="):
            out.append(words[idx].split("=", 1)[1])
        elif glued := re.fullmatch(r"-[iv0]*S(.+)", words[idx], re.S):  # `env -S"claude -p"`: ключ и текст слитно
            out.append(glued.group(1))
    return out


def _without_redirects(words: list[str]) -> list[int]:
    """Номера слов команды без перенаправлений: те стоят где угодно, в том числе между ключом и значением."""
    kept, pos = [], 0
    while pos < len(words):
        quoted = isinstance(words[pos], _Quoted)
        if not quoted and _REDIR_ONLY_RE.fullmatch(words[pos]):
            # `<<<\r -z x`: цель — сам CR, а `-z` уже аргумент; помеченное слово целью не считаем
            pos += 1 if getattr(words[pos + 1:pos + 2] and words[pos + 1], "near_cr", False) else 2
            continue
        if quoted or not _REDIR_WITH_TARGET_RE.fullmatch(words[pos]):
            kept.append(pos)
        pos += 1
    return kept


def _hermes_session(args: list[str]) -> bool:
    """Аргументы запускают сессию Hermes. Мимо запрета идут только справка, версия и известная
    служебная подкоманда; `chat`, вызов без подкоманды, разовый вопрос и всё непонятное
    (подстановка, сокращённый ключ, новая подкоманда) — сессия. Ключи после служебной
    подкоманды — её собственные (gateway run -q)."""
    words, pos = [args[i] for i in _without_redirects(args)], 0
    for i, word in enumerate(words):  # справка среди любых ключей: Hermes печатает её и выходит
        if _splits(word):
            break  # среди развёрнутых слов бывает и `--`: за ним `--help` — уже текст
        if i and words[i - 1] in _HERMES_VALUE + _HERMES_QUESTION + _HERMES_CHAT_VALUE:
            continue  # значение ключа
        if re.match(r"--[\w-]+=|-[A-Za-z]=", word):
            continue  # `--model=$MODEL`, `-q='$5'`: подстановка внутри значения, `--` тут не выйдет
        if word == "--" or "$" in word or "`" in word:
            break
        if word in ("-h", "--help"):
            return False
    while pos < len(words) and words[pos].startswith("-"):
        key, joined, _ = words[pos].partition("=")
        if _splits(words[pos]):
            return True
        if words[pos] in _HERMES_INFO:  # целиком: `--help=x` программа справкой не считает
            return False
        if key not in _HERMES_VALUE:  # разовый вопрос или ключ, смысл которого не известен
            return True
        if any(_splits(word) for word in words[pos:pos + (1 if joined else 2)]):  # `-m $M`: в M бывает и `x -q`
            return True
        pos += 1 if joined else 2  # `--model=` с пустым значением следующее слово не забирает
    rest = words[pos:]
    return not rest or _splits(rest[0]) or rest[0] not in _HERMES_SERVICE


def _orca_segment_is_forbidden(
    words: list[str],
    depth: int,
    *,
    piped_from: list[str] | None = None,
) -> bool:
    """Проверить один сегмент вызова: запретить агентные CLI, shell -c/eval и спавн Orca."""
    if not words:
        return False
    pos = _exec_head_index(words)
    nested_payloads = _shell_c_payloads(words, pos)
    if nested_payloads:
        if depth >= 3:
            return True  # fail-closed при исчерпании лимита вложенности
        for nested in nested_payloads:
            if spawns_external_agent(nested, depth=depth + 1):
                return True
    if pos >= len(words):
        return False
    head = os.path.basename(words[pos].strip("'\"();{}\\").rstrip("/"))
    if head in AGENT_EXECUTABLES or (head == "hermes" and _hermes_session(words[pos + 1:])):
        return True
    _is_exec_pipe_sink = head in _SHELL_INTERPRETERS
    if not _is_exec_pipe_sink and piped_from:
        if head == "sed":
            _is_exec_pipe_sink = not _is_safe_sed_tail(
                " ".join(shlex.quote(a) for a in words[pos + 1:]),
                allow_numeric_arith=True,
            )
        elif head in ("awk", "gawk", "mawk", "nawk"):
            _is_exec_pipe_sink = not _is_safe_awk_tail(
                " ".join(shlex.quote(a) for a in words[pos + 1:])
            )
    if _is_exec_pipe_sink and piped_from:
        if nested_payloads and all(
            not any(ch in p for ch in ";&|()\n") and _is_inert_simple_command(p)
            for p in nested_payloads
        ):
            return False
        if depth >= 3:
            return True
        p_head_idx = _exec_head_index(piped_from)
        p_head = (
            os.path.basename(piped_from[p_head_idx].strip("'\"();{}\\").rstrip("/"))
            if p_head_idx < len(piped_from)
            else ""
        )
        raw_args: list[str] = []
        p_idx = p_head_idx + 1
        while p_idx < len(piped_from):
            arg = piped_from[p_idx]
            if _REDIR_ONLY_RE.fullmatch(arg):
                p_idx += 2
                continue
            if _REDIR_WITH_TARGET_RE.fullmatch(arg):
                p_idx += 1
                continue
            raw_args.append(arg)
            p_idx += 1
        if p_head == "printf":
            # Разворачиваем базовую строку формата printf (`%s` / `%%` / `\n`) перед проверкой,
            # чтобы `printf 'echo %s\n' 'codex' | bash` проверялся как `echo codex`, а не `codex`.
            fmt_idx = 0
            while fmt_idx < len(raw_args) and raw_args[fmt_idx].startswith("-"):
                if raw_args[fmt_idx] == "--":
                    fmt_idx += 1
                    break
                if raw_args[fmt_idx] == "-v" and fmt_idx + 1 < len(raw_args):
                    fmt_idx += 2
                else:
                    fmt_idx += 1
            if fmt_idx < len(raw_args):
                fmt = raw_args[fmt_idx]
                vals = raw_args[fmt_idx + 1:]
                rendered_chunks: list[str] = []
                val_pos = 0
                while True:
                    out_chars: list[str] = []
                    fi = 0
                    used_arg = False
                    while fi < len(fmt):
                        if fmt[fi] == "%" and fi + 1 < len(fmt):
                            spec = fmt[fi + 1]
                            if spec == "%":
                                out_chars.append("%")
                                fi += 2
                                continue
                            if spec in ("s", "b", "q"):
                                val = vals[val_pos] if val_pos < len(vals) else ""
                                out_chars.append(shlex.quote(val) if spec == "q" else val)
                                val_pos += 1
                                used_arg = True
                                fi += 2
                                continue
                        if fmt[fi] == "\\" and fi + 1 < len(fmt):
                            esc = fmt[fi + 1]
                            out_chars.append({"n": "\n", "t": "\t", "r": "\r", "\\": "\\"}.get(esc, esc))
                            fi += 2
                            continue
                        out_chars.append(fmt[fi])
                        fi += 1
                    rendered_chunks.append("".join(out_chars))
                    if not used_arg or val_pos >= len(vals):
                        break
                rendered = "".join(rendered_chunks)
                if spawns_external_agent(rendered, depth=depth + 1):
                    return True
        else:
            for arg in raw_args:
                if not arg.startswith("-") and spawns_external_agent(arg, depth=depth + 1):
                    return True
    if head not in _ORCA_EXECUTABLES:
        return False

    args = words[pos + 1:]
    # Выделяем первые два позиционных аргумента (subcmd, action), пропуская флаги.
    i = 0
    positional: list[str] = []
    while i < len(args) and len(positional) < 2:
        tok = args[i]
        if tok == "--":
            positional.extend(args[i + 1:i + 1 + (2 - len(positional))])
            break
        if _REDIR_ONLY_RE.fullmatch(tok):
            i += 2
            continue
        if _REDIR_WITH_TARGET_RE.fullmatch(tok):
            i += 1
            continue
        if tok.startswith("-"):
            name, eq, _ = tok.partition("=")
            if name in _ORCA_GLOBAL_VAL_FLAGS and not eq:
                i += 2
            else:
                i += 1
            continue
        positional.append(tok)
        i += 1

    if len(positional) < 2:
        return False
    subcmd, action = positional[0], positional[1]
    if action in _ORCA_FORBIDDEN_ACTIONS.get(subcmd, ()):
        return True

    if subcmd == "terminal" and action in ("create", "split"):
        j = 0
        while j < len(args):
            tok = args[j]
            val = None
            if tok in ("--command", "-c") and j + 1 < len(args):
                val = args[j + 1]
                j += 2
            elif tok.startswith("--command="):
                val = tok.split("=", 1)[1]
                j += 1
            else:
                j += 1
            if val is not None:
                if _OPAQUE_SUBST_RE.search(val) or depth >= 3:
                    return True
                if spawns_external_agent(val, depth=depth + 1):
                    return True
    return False


_UNQUOTED_HEREDOC_RISK_RE = re.compile(
    r"\b(?:eval|sh|bash|zsh|ksh|dash|ash|fish|mksh|yash|csh|tcsh|orca|orca-ide|orca-dev|"
    + _AGENT_NAMES_RE + r")\b"
)
_INERT_HEREDOC_CONSUMERS = frozenset({
    "cat", "tee", "grep", "rg", "head", "tail", "wc", "sort", "uniq", "tr", "cut",
    "diff", "cmp", "jq", "base64", "md5sum", "sha256sum", "apply_patch",
})


# Python читает программу из stdin: тело `<<'EOF'` для него — код, а не команды
# оболочки (#1117). Для остальных языков действует обычная проверка.
_PYTHON_CONSUMER_RE = re.compile(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?")
_PYTHON_SAFE_FLAG_RE = re.compile(r"-[uIBSsEqbO]+")
_PYTHON_LAUNCH_RE = re.compile(
    r"run|call|check_call|check_output|getoutput|getstatusoutput|system|[pP]open|"
    r"spawn\w*|exec[lv]p?e?|posix_spawnp?|create_subprocess_(?:exec|shell)"
)
# Команда, которую разбор не осилил: отказ, только если в ней есть имя агента, `eval`
# или символы, записанные кодами (`$'\x63'`), — за ними имя не видно.
_UNPARSED_RISK_RE = re.compile(
    r"(?<![\w.])(?<!\w-)(?:" + _AGENT_NAMES_RE + "|"
    r"orca|orca-ide|orca-dev|eval)(?![\w/.-])"
)
_ANSI_C_CODE_RE = re.compile(r"\$'(?:[^'\\]|\\.)*?\\[xuU0-7c]", re.DOTALL)


_POSIX_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_RAW_REDIR_PREFIX_RE = re.compile(r"(?:[0-9]+)?(?:<>|>>|>&|<&|>\||[<>])|&>>?")


def _has_shell_substitution(s: str) -> bool:
    """True, если в строке есть подстановка команды/процесса (`$(...)`, `` `...` ``, `<(...)`, `>(...)`)
    вне одинарных кавычек, или незакрытая кавычка."""
    n = len(s)
    i = 0
    quote = ""
    at_word_start = True
    while i < n:
        c = s[i]
        if quote == "'":
            if c == "'":
                quote = ""
            i += 1
        elif quote == '"':
            if c == "\\" and i + 1 < n:
                i += 2
            elif c == "`" or s.startswith("$(", i):
                return True
            elif c == '"':
                quote = ""
                i += 1
            else:
                i += 1
        else:
            if c == "\\" and i + 1 < n:
                at_word_start = False
                i += 2
            elif c in "'\"":
                at_word_start = False
                quote = c
                i += 1
            elif c == "#" and at_word_start:
                break
            elif c == "`" or s.startswith("$(", i) or s.startswith("<(", i) or s.startswith(">(", i):
                return True
            else:
                at_word_start = c in " \t;&|()<>"
                i += 1
    return bool(quote)


def _last_command_slice(before: str) -> str | None:
    """Вернуть хвост `before` после последнего неэкранированного разделителя команд
    (`;`, `&`, `|`, `(`, `{`, `\\n`) на верхнем уровне, не путая редиректы (`2>&1`, `>|`, `&>`)
    и вложенные подстановки (`$(...)`, `<(...)`, `>(...)`, `` `...` ``) с разделителями.
    Для `$(...)`/`<(...)`/`>(...)` используется полный разборщик `_extract_dollar_subst`
    (с грамматикой `case ... in pat) ...;; esac`). При незакрытой кавычке/подстановке вернуть None."""
    n = len(before)
    i = 0
    quote = ""
    in_bt = False
    at_word_start = True
    last_sep = 0
    while i < n:
        c = before[i]
        if quote == "'":
            if c == "'":
                quote = ""
            i += 1
        elif quote == '"':
            if c == "\\" and i + 1 < n:
                i += 2
            elif c == "`":
                in_bt = not in_bt
                i += 1
            elif before.startswith("$(", i):
                res = _extract_dollar_subst(before, i)
                if res is None:
                    return None
                i = res[1]
            elif c == '"':
                quote = ""
                i += 1
            else:
                i += 1
        else:
            if c == "\\" and i + 1 < n:
                at_word_start = False
                i += 2
            elif c in "'\"":
                at_word_start = False
                quote = c
                i += 1
            elif c == "`":
                at_word_start = False
                in_bt = not in_bt
                i += 1
            elif before.startswith("$(", i) or before.startswith("<(", i) or before.startswith(">(", i):
                at_word_start = False
                res = _extract_dollar_subst(before, i)
                if res is None:
                    return None
                i = res[1]
            elif in_bt:
                i += 1
            else:
                m_redir = _RAW_REDIR_PREFIX_RE.match(before, i)
                if m_redir:
                    at_word_start = True
                    i = m_redir.end()
                elif c in ";&|\n":
                    last_sep = i + 1
                    at_word_start = True
                    i += 1
                elif c == "(" and at_word_start:
                    last_sep = i + 1
                    at_word_start = True
                    i += 1
                elif c == "{" and at_word_start and (i + 1 == n or before[i + 1] in " \t\n"):
                    last_sep = i + 1
                    at_word_start = True
                    i += 1
                else:
                    at_word_start = c in " \t)"
                    i += 1
    if quote or in_bt:
        return None
    return before[last_sep:]


def _tail_closes_group_into_pipe(tail: str) -> bool:
    """True, если в `tail` после `;`/`||`/`&` есть некавыченное закрытие группы `)`/`}`,
    вывод которой затем уходит в конвейер `|` (например `{ cat <<'EOF'; } | bash`),
    или незакрытая кавычка."""
    n = len(tail)
    i = 0
    quote = ""
    at_word_start = True
    closed_group = False
    while i < n:
        c = tail[i]
        if quote == "'":
            if c == "'":
                quote = ""
            i += 1
        elif quote == '"':
            if c == "\\" and i + 1 < n:
                i += 2
            elif c == '"':
                quote = ""
                i += 1
            else:
                i += 1
        else:
            if c == "\\" and i + 1 < n:
                at_word_start = False
                i += 2
            elif c in "'\"":
                at_word_start = False
                quote = c
                i += 1
            elif c == "#" and at_word_start:
                break
            else:
                m_redir = _RAW_REDIR_PREFIX_RE.match(tail, i)
                if m_redir:
                    if closed_group:
                        k = m_redir.end()
                        while k < n and tail[k] in " \t":
                            k += 1
                        if (
                            tail.startswith(">(", k)
                            or tail.startswith("<(", k)
                            or tail.startswith("$(", k)
                            or (k < n and tail[k] == "`")
                        ):
                            return True
                    at_word_start = True
                    i = m_redir.end()
                elif tail.startswith("||", i):
                    closed_group = False
                    at_word_start = True
                    i += 2
                elif c == "|":
                    if closed_group:
                        return True
                    at_word_start = True
                    i += 1
                elif c in ";&\n":
                    closed_group = False
                    at_word_start = True
                    i += 1
                elif c == ")" or (c == "}" and at_word_start):
                    closed_group = True
                    at_word_start = True
                    i += 1
                else:
                    at_word_start = c in " \t"
                    i += 1
    return bool(quote)


def _split_after_pipe_stages(after: str, *, allow_trailing_empty: bool = False) -> list[str] | None:
    """Разбить хвост строки после ограничителя heredoc по конвейеру `|` / `|&`.
    Вернуть None при любых неэкранированных `;`, `&`, `||`, `(`, `)` (не являющихся
    частью редиректа вроде `2>&1`, `>|`, `&>`), незакрытой кавычке или пустой стадии конвейера."""
    stages: list[str] = []
    n = len(after)
    i = 0
    seg_start = 0
    quote = ""
    at_word_start = True
    while i < n:
        c = after[i]
        if quote == "'":
            if c == "'":
                quote = ""
            i += 1
        elif quote == '"':
            if c == "\\" and i + 1 < n:
                i += 2
            elif c == '"':
                quote = ""
                i += 1
            else:
                i += 1
        else:
            if c == "\\" and i + 1 < n:
                at_word_start = False
                i += 2
            elif c in "'\"":
                at_word_start = False
                quote = c
                i += 1
            elif c == "#" and at_word_start:
                break
            else:
                m_redir = _RAW_REDIR_PREFIX_RE.match(after, i)
                if m_redir:
                    at_word_start = True
                    i = m_redir.end()
                elif after.startswith("||", i):
                    if _tail_closes_group_into_pipe(after[i + 2:]):
                        return None
                    break
                elif after.startswith("|&", i):
                    stages.append(after[seg_start:i])
                    at_word_start = True
                    i += 2
                    seg_start = i
                elif c == "|":
                    stages.append(after[seg_start:i])
                    at_word_start = True
                    i += 1
                    seg_start = i
                elif c in ";&":
                    if _tail_closes_group_into_pipe(after[i + 1:]):
                        return None
                    break
                elif c == "(":
                    return None
                elif c == ")":
                    at_word_start = True
                    i += 1
                else:
                    at_word_start = c in " \t)"
                    i += 1
    if quote:
        return None
    stages.append(after[seg_start:i])
    check_stages = stages[1:-1] if (allow_trailing_empty and len(stages) > 1) else stages[1:]
    if any(not st.strip() for st in check_stages):
        return None
    return stages


_SAFE_SED_FLAGS = frozenset(("-n", "-r", "-E", "--quiet", "--silent", "--regexp-extended"))
_SAFE_SED_SUB_RE = re.compile(r"^s([^\s\\])(?:\\.|(?!\1)[^\\])*\1(?:\\.|(?!\1)[^\\])*\1[gpIi0-9]*$")
_SAFE_SED_ADDR_CMD_RE = re.compile(
    r"^(?:(?:\d+|\$|/(?:\\.|[^/\\\n])+/)(?:\s*,\s*(?:\d+|\$|/(?:\\.|[^/\\\n])+/))?\s*(?:!\s*)?)?[pdq=]$"
)
_PURE_NUMERIC_ARITH_RE = re.compile(r"\$\[[0-9+\-*/%() ]+\]")
_AWK_EXEC_OR_IO_RE = re.compile(
    r"\bsystem\b|\bgetline\b|@include\b|@load\b|\||>>|\bprintf?\b[^;}\n]*>"
)


def _extract_static_literal_args(rest: str, *, allow_numeric_arith: bool = False) -> list[str] | None:
    """Разобрать хвост простой команды на список заведомо статических (литеральных) аргументов
    без раскрытий оболочки (`$VAR`, `$(...)`, `` `...` ``, неэкранированных `*?[{`)."""
    if _has_shell_substitution(rest):
        return None
    n = len(rest)
    i = 0
    args: list[str] = []
    while i < n:
        while i < n and rest[i] in " \t\r)":
            i += 1
        if i >= n:
            break
        m_redir = _RAW_REDIR_PREFIX_RE.match(rest, i)
        if m_redir:
            i = m_redir.end()
            while i < n and rest[i] in " \t":
                i += 1
            while i < n and rest[i] not in " \t\r\n;&|<>()":
                c = rest[i]
                if c == "'":
                    j = rest.find("'", i + 1)
                    if j < 0:
                        return None
                    i = j + 1
                elif c == '"':
                    i += 1
                    while i < n and rest[i] != '"':
                        i += 2 if rest[i] == "\\" and i + 1 < n else 1
                    if i >= n:
                        return None
                    i += 1
                elif c == "\\" and i + 1 < n:
                    i += 2
                else:
                    i += 1
            continue
        start = i
        quote = ""
        while i < n and (quote or rest[i] not in " \t\r\n;&|<>()"):
            c = rest[i]
            if quote == "'":
                if c == "'":
                    quote = ""
                i += 1
            elif quote == '"':
                if c == "\\" and i + 1 < n:
                    i += 2
                elif c == '"':
                    quote = ""
                    i += 1
                else:
                    i += 1
            else:
                if c == "\\" and i + 1 < n:
                    i += 2
                elif c in "'\"":
                    quote = c
                    i += 1
                elif c in "*?[{":
                    return None
                else:
                    i += 1
        if quote or i == start:
            return None
        raw_arg = rest[start:i]
        if allow_numeric_arith and raw_arg.startswith('"') and raw_arg.endswith('"'):
            raw_arg = _PURE_NUMERIC_ARITH_RE.sub("0", raw_arg)
        lit = _unquote_literal_word(raw_arg)
        if lit is None:
            return None
        args.append(lit)
    return args


def _is_safe_sed_tail(rest: str, *, allow_numeric_arith: bool = False) -> bool:
    """True только для чистого текстового `sed` со статическими аргументами, без записи в файл
    (`-i`, `w`), без `-f` и без исполняющего флага/команды `e` (только `s/.../.../[gpIi0-9]*`).
    При `allow_numeric_arith=True` внутри замены допускается чистая числовая арифметика `$[1+2]`."""
    args = _extract_static_literal_args(rest, allow_numeric_arith=allow_numeric_arith)
    if not args:
        return False
    exprs: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in _SAFE_SED_FLAGS:
            idx += 1
        elif tok == "-e" and idx + 1 < len(args):
            exprs.append(args[idx + 1])
            idx += 2
        elif tok.startswith("-"):
            return False
        elif not exprs:
            exprs.append(tok)
            idx += 1
        else:
            return False
    return bool(exprs) and all(
        _SAFE_SED_SUB_RE.match(e) is not None or _SAFE_SED_ADDR_CMD_RE.match(e.strip()) is not None
        for e in exprs
    )


def _is_safe_awk_tail(rest: str) -> bool:
    """True только для чистого текстового `awk` со статической программой (без `-f`/`-i`/`-l`,
    без `system`, `getline`, конвейеров `|` и файловых перенаправлений `<`/`>`)."""
    args = _extract_static_literal_args(rest)
    if not args:
        return False
    prog: str | None = None
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "-F" and idx + 1 < len(args):
            idx += 2
        elif tok.startswith("-F") and len(tok) > 2:
            idx += 1
        elif tok == "-v" and idx + 1 < len(args):
            idx += 2
        elif tok.startswith("-"):
            return False
        elif prog is None:
            prog = tok
            idx += 1
        else:
            return False
    if prog is None:
        return False
    prog_no_str = re.sub(r'"(?:\\.|[^"\\])*"', '""', prog)
    return _AWK_EXEC_OR_IO_RE.search(prog_no_str) is None


def _reads_program_from_stdin(rest: str) -> bool:
    """True, если у интерпретатора нет своего кода (`-c`, `-e`, `-m`) и файла скрипта:
    только тогда тело heredoc — программа, а не данные для другой программы."""
    try:
        words = shlex.split(rest)
    except ValueError:
        return False
    i = 0
    while i < len(words):
        if _REDIR_ONLY_RE.fullmatch(words[i]):
            i += 2
        elif _REDIR_WITH_TARGET_RE.fullmatch(words[i]) or _PYTHON_SAFE_FLAG_RE.fullmatch(words[i]):
            i += 1
        else:
            return words[i] == "-"
    return True


_PATH_WRAPPERS = ("Path", "PurePath", "PosixPath", "str", "fspath", "expanduser")


def _python_launches_agent(body: str, depth: int) -> bool | None:
    """True, если вызов запуска в программе получает команду, запрещённую и в оболочке;
    None, если тело не разбирается как Python.

    Видны строки в самом вызове и в переменной, которой они присвоены. Команда, собранная
    из частей или переданная через свою функцию, не отслеживается.
    """
    import ast
    import warnings

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(body)
        nodes = list(ast.walk(tree))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    assigned: dict[str, list[ast.AST]] = {}
    for node in nodes:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            for target in targets:
                if isinstance(target, ast.Name):
                    assigned.setdefault(target.id, []).append(node.value)

    known: dict[str, list[str]] = {}

    def words(node: ast.AST) -> list[str]:
        if isinstance(node, ast.Name):
            if node.id not in known:
                known[node.id] = []  # переменная через саму себя; один расчёт на имя, с пределом
                known[node.id] = [w for value in assigned.get(node.id, ()) for w in words(value)][:200]
            return known[node.id]
        if isinstance(node, ast.Constant):
            value = node.value
            return [value.decode("utf-8", "replace") if isinstance(value, bytes) else value] \
                if isinstance(value, (str, bytes)) else []
        if isinstance(node, ast.JoinedStr):
            return ["".join(str(v.value) if isinstance(v, ast.Constant) else
                            next(iter(words(v)), "_") for v in node.values)]
        return [w for child in ast.iter_child_nodes(node) for w in words(child)]

    def hermes_args(node: ast.AST, seen: tuple[str, ...] = ()) -> list[str]:
        """Как words, но слово, известное только при запуске, видно: на его месте `$_`."""
        if isinstance(node, (ast.List, ast.Tuple)):
            return [w for item in node.elts for w in hermes_args(item, seen)]
        if isinstance(node, ast.BinOp):
            return hermes_args(node.left, seen) + hermes_args(node.right, seen)
        if isinstance(node, ast.Starred):
            return hermes_args(node.value, seen)
        if isinstance(node, ast.Name) and len(assigned.get(node.id, ())) == 1 and node.id not in seen and len(seen) < 3:
            return hermes_args(assigned[node.id][0], (*seen, node.id))
        if isinstance(node, ast.JoinedStr):
            return ["".join(str(v.value) if isinstance(v, ast.Constant) else " ".join(hermes_args(v.value, seen))
                            for v in node.values)]
        if isinstance(node, ast.Constant):
            return words(node) or ["$_"]
        if (isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords
                and (getattr(node.func, "attr", None) or getattr(node.func, "id", "")) in _PATH_WRAPPERS):
            return hermes_args(node.args[0], seen)
        # переменная с несколькими значениями: видно только имя агента
        return [w for w in words(node) if os.path.basename(w) in AGENT_EXECUTABLES | {"hermes"}][:1] or ["$_"]

    commands: list[str] = []
    separate = dict(assigned)
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", None) or getattr(node.func, "id", "")
        if not _PYTHON_LAUNCH_RE.fullmatch(name):
            continue
        if name == "run" and getattr(getattr(node.func, "value", None), "id", "") == "asyncio":
            continue  # запускает корутину, а не программу; процесс внутри неё — отдельный вызов
        args = [*node.args[:1], *(k.value for k in node.keywords
                              if k.arg not in ("cwd", "env", "input", "stdin", "stdout", "stderr", "encoding", "errors"))]
        variants = [[v] for v in args] + [node.args]
        # exec*(путь, argv…), spawn*(режим, путь, argv…): сама команда — argv
        if name.startswith(("exec", "posix_spawn")):
            variants.append(node.args[1:])
        elif name.startswith("spawn"):
            variants.append(node.args[2:])
        if name.startswith(("exec", "posix_spawn", "spawn")):
            path = 1 if name.startswith("spawn") else 0  # что запустить, решает путь; первое слово argv — лишь имя
            program = [w for part in node.args[path:path + 1] for w in words(part)]
            if program and os.path.basename(program[0]) == "hermes":
                argv = [w for part in node.args[path + 1:] for w in hermes_args(part)]
                commands.append(shlex.join(["hermes", *argv[1:]]))
                continue
        for arg in args:  # переменной присваивали несколько раз: каждое значение отдельно
            if isinstance(arg, ast.Name):
                variants += [[v] for v in separate.pop(arg.id, ())]
        for variant in variants:
            found = [w for part in variant for w in words(part)]
            if found:
                if any("hermes" in w for w in found):  # у Hermes решают аргументы
                    if len(found) == 1 and len(node.args) > 1 and variant == node.args[:1]:
                        continue  # f(программа, слово, слово): вызов целиком — среди следующих вариантов
                    if any(name in w for w in found for name in AGENT_EXECUTABLES):
                        # другой агент ищется, как и без Hermes рядом
                        commands += [w for w in found[:1] if os.path.basename(w) != "hermes"] + [shlex.join(found)]
                    found = [w for part in variant for w in hermes_args(part)]
                    if any(k.arg == "shell" and not (isinstance(k.value, ast.Constant) and not k.value.value)
                           for k in node.keywords):
                        del found[1:]  # shell=True: из списка оболочка выполняет только первое слово
                    if found[0] == "$_":  # неизвестная программа может быть обёрткой: Hermes проверяется сам
                        at = next((i for i, w in enumerate(found) if os.path.basename(w) == "hermes"), 0)
                        found = found[at:]
                if os.path.basename(found[0]) != "hermes":
                    commands.append(found[0])
                commands.append(shlex.join(found))
    # Без имени агента строка не опасна, даже если это не команда (SQL, шаблон).
    return any(
        _UNPARSED_RISK_RE.search(re.sub(r"['\"\\]", "", c)) and spawns_external_agent(c, depth=depth + 1)
        for c in commands
    )


def _is_inert_simple_command(s: str, *, python: bool = False) -> bool:
    """True, если простая команда `s` после пропуска реальных POSIX-присваиваний и редиректов
    начинается с заведомо инертного потребителя данных из `_INERT_HEREDOC_CONSUMERS`
    (при `python=True` — с интерпретатора из `_PYTHON_CONSUMER_RE`)."""
    n = len(s)
    i = 0

    def skip_word(pos: int) -> int | None:
        while pos < n and s[pos] not in " \t\r\n;&|<>()":
            c = s[pos]
            if c == "'":
                j = s.find("'", pos + 1)
                if j < 0:
                    return None
                pos = j + 1
            elif c == '"':
                pos += 1
                while pos < n and s[pos] != '"':
                    if s[pos] == "\\" and pos + 1 < n:
                        pos += 2
                    else:
                        pos += 1
                if pos >= n:
                    return None
                pos += 1
            elif c == "\\" and pos + 1 < n:
                pos += 2
            else:
                pos += 1
        return pos

    while i < n:
        while i < n and s[i] in " \t\r":
            i += 1
        if i >= n:
            return False
        m_assign = _POSIX_ASSIGN_RE.match(s, i)
        if m_assign:
            nxt = skip_word(m_assign.end())
            if nxt is None:
                return False
            i = nxt
            continue
        m_redir = _RAW_REDIR_PREFIX_RE.match(s, i)
        if m_redir:
            i = m_redir.end()
            while i < n and s[i] in " \t":
                i += 1
            nxt = skip_word(i)
            if nxt is None:
                return False
            i = nxt
            continue
        end = skip_word(i)
        if end is None or end == i:
            return False
        if _has_shell_substitution(s[:i]):
            return False
        cmd = _unquote_literal_word(s[i:end])
        if not cmd:
            return False
        base = os.path.basename(cmd)
        if python:
            return bool(_PYTHON_CONSUMER_RE.fullmatch(base)) and _reads_program_from_stdin(s[end:])
        if base in _INERT_HEREDOC_CONSUMERS:
            return not _tail_closes_group_into_pipe(f") {s[end:]}")
        if base == "sed":
            return _is_safe_sed_tail(s[end:], allow_numeric_arith=True)
        if base in ("awk", "gawk", "mawk", "nawk"):
            return _is_safe_awk_tail(s[end:])
        return False
    return False


_BASH_DOLLAR_EXPAND_NEXT = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789{@*#?$!-(["
)


def _unquote_literal_word(raw: str) -> str | None:
    """Снять кавычки и экранирование со статического слова; вернуть None, если есть
    неэкранированное раскрытие оболочки (`$VAR`/`$(...)`/`` `...` ``) или незакрытая кавычка.
    Буквальный `$` (например `s/a$/good/`), не начинающий раскрытие Bash, сохраняется."""
    out: list[str] = []
    n = len(raw)
    i = 0
    quote = ""
    while i < n:
        c = raw[i]
        if quote == "'":
            if c == "'":
                quote = ""
            else:
                out.append(c)
            i += 1
        elif quote == '"':
            if c == "\\" and i + 1 < n:
                nxt = raw[i + 1]
                if nxt in ('"', "\\", "$", "`"):
                    out.append(nxt)
                else:
                    out.append("\\")
                    out.append(nxt)
                i += 2
            elif c == "`":
                return None
            elif c == "$":
                if i + 1 < n and raw[i + 1] in _BASH_DOLLAR_EXPAND_NEXT:
                    return None
                out.append("$")
                i += 1
            elif c == '"':
                quote = ""
                i += 1
            else:
                out.append(c)
                i += 1
        else:
            if c == "\\" and i + 1 < n:
                out.append(raw[i + 1])
                i += 2
            elif c == "\\":
                return None
            elif c in "'\"":
                quote = c
                i += 1
            elif c == "`":
                return None
            elif c == "$":
                if i + 1 < n and (raw[i + 1] in _BASH_DOLLAR_EXPAND_NEXT or raw[i + 1] in "'\""):
                    return None
                out.append("$")
                i += 1
            else:
                out.append(c)
                i += 1
    if quote:
        return None
    return "".join(out)


def _opener_is_known_inert_consumer(before: str, after: str, *, python: bool = False) -> bool:
    """True только если простая команда, к которой относится `<<`, и все последующие стадии
    конвейера `|` в `after` вызывают заведомо инертные потребители данных (например `cat`, `'cat'`,
    `true; cat`, `<<'EOF' cat`, `cat <<'EOF' | wc -l`, `LABEL="two words" cat`), без подстановок
    команд/процессов и без `;`/`&`/`||` в `after`.
    Префикс разбирается по исходной строке до снятия кавычек, чтобы `'A=1' cat` или `A\\=1 cat`
    не путались с POSIX-присваиванием."""
    stages = _split_after_pipe_stages(after)
    if stages is None:
        return False
    cmd_before = _last_command_slice(before)
    if cmd_before is None:
        return False
    if not _is_inert_simple_command(f"{cmd_before} {stages[0]}", python=python):
        return False
    return all(_is_inert_simple_command(stage) for stage in stages[1:])


def _strip_inert_unquoted_heredocs(cmd: str, *, depth: int = 0) -> str | None:
    """Снять тела необолочечных unquoted heredoc-ов (`cat <<EOF\\nit's\\nEOF`),
    если в теле нет подстановок `$()` / `` ` `` и строка открытия не кормит оболочку.
    Иначе одиночный апостроф в теле (`it's`) ложно трактовался бы как незакрытая кавычка.
    """
    from hook_command_text import _HEREDOC_WORD

    lines = cmd.split("\n")
    out: list[str] = []
    quote = ""
    cont_prefix = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        n = len(line)
        openers = []
        hash_seen = False
        comment_pos = n
        at_word_start = True
        line_continued = False
        j = 0
        while j < n:
            c = line[j]
            if quote == "'":
                if c == "'":
                    quote = ""
                j += 1
            elif quote == '"':
                if c == "`":
                    return cmd
                if line.startswith("$(", j):
                    ext = _extract_dollar_subst(line, j)
                    if ext is None:
                        return cmd
                    j = ext[1]
                    continue
                if c == '"':
                    quote = ""
                j += 2 if c == "\\" else 1
            elif c == "\\":
                if j == n - 1:
                    if openers:
                        return cmd
                    cont_prefix += line[:-1]
                    line_continued = True
                    break
                at_word_start = False
                j += 2
            elif line.startswith("$'", j):
                return cmd
            elif c in "'\"":
                at_word_start = False
                quote = c
                j += 1
            elif c == "#":
                if at_word_start:
                    comment_pos = j
                    break
                hash_seen = True
                at_word_start = False
                j += 1
            elif line.startswith("<<<", j):
                at_word_start = True
                j += 3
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
                openers.append((j, m.end(), delim, not hash_seen, dash, delim != m.group(0)))
                at_word_start = False
                j = m.end()
            else:
                at_word_start = c in " \t;&|()<>"
                j += 1
        out.append(line)
        i += 1
        if line_continued:
            continue
        if openers and quote:
            return cmd
        for start, end, delim, candidate, dash, is_quoted in openers:
            body = i
            while i < len(lines) and (lines[i].lstrip("\t") if dash else lines[i]) != delim:
                if lines[i].strip() == delim:
                    return cmd
                i += 1
            if i == len(lines):
                return None
            body_text = "\n".join(lines[body:i])
            head = cont_prefix + line[:start]
            tail = line[end:comment_pos]
            eff_tail = tail
            next_idx = i + 1
            while True:
                st = _split_after_pipe_stages(eff_tail, allow_trailing_empty=True)
                if st is None or len(st) <= 1 or st[-1].strip():
                    break
                while next_idx < len(lines) and (not lines[next_idx].strip() or lines[next_idx].lstrip().startswith("#")):
                    next_idx += 1
                if next_idx >= len(lines):
                    break
                eff_tail = f"{'|'.join(st[:-1])} | {lines[next_idx]}"
                next_idx += 1
            base_inert = (
                candidate
                and len(openers) == 1
                and _opener_is_known_inert_consumer(head, eff_tail)
            )
            if is_quoted:
                inert = base_inert
                if (
                    not inert
                    and candidate
                    and len(openers) == 1
                    and _opener_is_known_inert_consumer(head, eff_tail, python=True)
                ):
                    launches = depth >= 3 or _python_launches_agent(
                        re.sub(r"(?m)^\t+", "", body_text) if dash else body_text, depth
                    )
                    if launches:
                        return None  # программа сама запускает агента
                    inert = launches is False
            else:
                dequoted_body = re.sub(r"['\"\\]", "", body_text)
                body_benign = (
                    "$(" not in body_text
                    and "`" not in body_text
                    and "$'" not in body_text
                    and not _UNQUOTED_HEREDOC_RISK_RE.search(body_text)
                    and not _UNQUOTED_HEREDOC_RISK_RE.search(dequoted_body)
                )
                inert = base_inert and body_benign
            if not inert:
                out.extend(lines[body:i])
            out.append(lines[i])
            i += 1
        cont_prefix = ""
    if quote:
        return cmd
    return "\n".join(out)


def _unparsed_is_risky(command: str) -> bool:
    """Решение для команды, которую не удалось разобрать: опасна, если может назвать агента
    или если её не принимает и сам bash (`bash -n` проверяет синтаксис, ничего не выполняя)."""
    import subprocess

    if _ANSI_C_CODE_RE.search(command):
        return True
    joined = command.replace("\\\n", "")
    if _UNPARSED_RISK_RE.search(joined) or _UNPARSED_RISK_RE.search(re.sub(r"['\"\\]", "", joined)):
        return True
    try:
        check = subprocess.run(["/bin/bash", "--norc", "--noprofile", "-n"], input=command.encode("utf-8", "replace"),
                               env={}, capture_output=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return True
    return check.returncode != 0 or b"here-document" in check.stderr


def spawns_external_agent(command: str, *, depth: int = 0) -> bool:
    """True, если в ЛЮБОМ сегменте команды есть прямой запуск агента или Orca-воркера.

    Ошибка разбора (незакрытая кавычка/подстановка) или исчерпание лимита вложенности —
    отказ (True), если в тексте есть имя агента, `eval`, символы кодами или текст не
    принимает сам bash (#1117).
    """
    cleaned = _strip_inert_unquoted_heredocs(command, depth=depth)
    if cleaned is None:
        return True
    parsed = _tokenize_shell(cleaned)
    if parsed is None:
        return _unparsed_is_risky(cleaned)
    segments, substitutions = parsed
    if substitutions:
        if depth >= 3:
            return _unparsed_is_risky(cleaned)
        for inner in substitutions:
            if spawns_external_agent(inner, depth=depth + 1):
                return True
    prev_words: list[str] | None = None
    for words, is_piped in segments:
        if _orca_segment_is_forbidden(
            words, depth, piped_from=prev_words if is_piped else None
        ):
            return True
        prev_words = words
    return False


_MESSAGE_OPEN_RE = re.compile(
    r"""((?:[\w\s=./:,@%+&|;-]|'[^']*'|"(?:[^"`\\$]|\$\w)*")*)"\$\(cat <<(['"])([A-Za-z0-9]+)\2\n""")
_MESSAGE_COMMAND_RE = re.compile(
    r"\s*(?:git (?:commit|tag)|gh (?:pr|issue|release) (?:create|edit|comment|close|merge|review))\s")


# Послабления ниже (#1140) действуют, только если больше нигде в команде имени агента нет: часть запусков
# (`time -p codex …`, `$@codex`) обычная проверка не видит, и останавливало их лишь соседство со скрытым текстом
_AGENT_NAME_RE = re.compile(r"(?<!\w)(?:%s)(?![\w./-])" % "|".join(
    sorted(map(re.escape, AGENT_EXECUTABLES | _ORCA_EXECUTABLES | {"hermes"}))))
_STDIN_MESSAGE_RE = re.compile(
    r"""((?:[\w\s=./:,@%+&|;-]|'[^']*'|"(?:[^"`\\$]|\$\w)*")*) <<[ \t]*(['"])([\w-]+)\2\n""", re.ASCII)
_STDIN_COMMAND_RE = re.compile(
    r"\s*git(?: -C [\w./~-]+)? commit%s (?:-[aqsSn]*F ?|--file[ =])-%s\Z" % (
        (r"(?: (?:-[aqsSn]+|--(?:all|quiet|signoff|no-verify|amend|no-edit|allow-empty)))*",) * 2))
# до коммита — только cd и git: alias, source или PATH= подменили бы сам git, и тело ушло бы в оболочку
_STDIN_BEFORE_RE = re.compile(r"\s*(?:(?:cd|git)\s.*)?", re.S)


# после текста — только простые слова: в `$@codex` или `{codex,exec}` агента не видно (#1140), и послабление
# для текста не должно пропустить команду, которую без него хук остановил бы
_STDIN_AFTER_RE = re.compile(r"""(?:[\w\s=./:,@%+&|;>-]|'[^']*'|"(?:[^"`\\$]|\$\?)*")*""", re.ASCII)


def _mask_stdin_message(command: str) -> str:
    """То же для `git commit -F - <<'EOF'`: тело идёт в git на вход, bash его не выполняет."""
    m = _STDIN_MESSAGE_RE.match(command)
    if not m:
        return command
    *before, commit = re.split(r"[;&|\n]", re.sub(r"'[^']*'|\"[^\"]*\"", "x", m.group(1)))
    if not _STDIN_COMMAND_RE.match(commit) or not all(_STDIN_BEFORE_RE.fullmatch(part) for part in before):
        return command
    body = re.match(r"(?:(?!%s\n|%s\Z).*\n)*" % (m.group(3), m.group(3)), command[m.end():]).group(0)
    after = command[m.end() + len(body):]
    if (not re.match(r"%s(?:\n|\Z)" % m.group(3), after) or not _STDIN_AFTER_RE.fullmatch(after)
            or _AGENT_NAME_RE.search(m.group(1) + after)):
        return command
    return m.group(0) + re.sub(r"[^\n]", "_", body) + after


# Справка, версия и статус входа агента не запускают (#1140). Разборщик команд тут не участвует: смотрим
# только начало команды из простых слов и кавычек без подстановок — до первого иного знака границы видны сами.
_PLAIN_PIECE_RE = re.compile(
    r"""((?:[\w \t=./:,@%+~-]|\d?>&\d|>|'[^']*'|"[^"`\\$]*")*)((?:[;|\n]|&(?!>))\s*(?:(?:[;|]|&(?!>))\s*)*|\Z|)""", re.ASCII)
_AGENT_INFO_RE = re.compile(
    r"(?:CODEX_HOME=[\w./-]+ )?(?:timeout \d+ )?(?:[\w.~-]*/[\w./-]*)?"
    r"(?:(?:%s) --(?:version|help)|claude -[hv]|codex (?:-[hV]|login status))(?: (?:2>&1|2?> ?/dev/null))*[ \t]*"
    % "|".join(sorted(map(re.escape, AGENT_EXECUTABLES))), re.ASCII)
_INFO_READER_RE = re.compile(r"(?:head|tail|grep|wc)(?:\s|\Z)")
# alias, source или PATH= меняют, что запустится под этим именем
_RENAME_RE = re.compile(r"\b(?:alias|expand_aliases|source|hash|eval|enable|function|PATH=|BASH_ENV)|(?:^|[\s;&|])\.\s")


def _mask_agent_info(command: str) -> str:
    """Заменить на `true` простые команды, которые целиком — справка, версия или статус входа агента.

    Остальное судит обычная проверка. На входе конвейера справка не проходит, её вывод читают только
    head, tail, grep и wc: в другой программе текст справки мог бы стать командами."""
    pieces, pos = [], len(command) - len(command.lstrip(" \t\n"))
    lead = command[:pos]
    while True:
        m = _PLAIN_PIECE_RE.match(command, pos)
        ended = bool(m.group(2)) or m.end() == len(command)
        if ended:
            pieces.append([m.group(1), m.group(2)])
        if not ended or m.end() == len(command):
            break
        pos = m.end()
    rest = command[pos if not ended else len(command):]
    if _RENAME_RE.search(command):
        return command
    joints = ["", *(sep.strip() for _, sep in pieces)]
    for n, piece in enumerate(pieces):
        if joints[n] not in ("", ";", "&", "&&", "||") or not _AGENT_INFO_RE.fullmatch(piece[0]):
            continue
        last = n
        while joints[last + 1] == "|" and last + 1 < len(pieces) and _INFO_READER_RE.match(pieces[last + 1][0]):
            last += 1
        if joints[last + 1] in ("", ";", "&", "&&", "||"):
            piece[0] = "true "
    masked = lead + "".join(text + sep for text, sep in pieces) + rest
    return command if _AGENT_NAME_RE.search(masked) else masked


def _mask_message_bodies(command: str) -> str:
    """Скрыть кавычки и скобки в тексте сообщения `git commit -m "$(cat <<'EOF' … EOF\n)"`.

    Для bash тело такого heredoc — данные, а разборщик ниже считает в нём скобки, и пункт
    `1)` рвёт подстановку. Узко намеренно: только git/gh с текстом, до heredoc — одни
    простые слова и целые кавычки (без `#`, `<`, `\\`, скобок). Всё прочее не меняется,
    и строение команды тоже: заменяются знаки внутри тела, один к одному."""
    out = flat = ""
    rest = command
    while m := _MESSAGE_OPEN_RE.match(rest):
        flat += re.sub(r"'[^']*'|\"[^\"]*\"", "x", m.group(1))
        # строка `EOF)` внутри `$(` для bash тоже конец тела: любая строка с началом-ограничителем рвёт текст
        body = re.match(r"(?:(?![ \t]*%s).*\n)*" % m.group(3), rest[m.end():]).group(0)
        tail = re.match(r"%s\n\s*\)\"" % m.group(3), rest[m.end() + len(body):])
        if not tail or not _MESSAGE_COMMAND_RE.match(re.split(r"[;&|\n]", flat)[-1]):
            break
        out += m.group(0) + re.sub(r"[()`'\"\\]", "_", body) + tail.group(0)
        flat += "x"
        rest = rest[m.end() + len(body) + tail.end():]
    return out + rest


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

    # команда списком сейчас склеится в текст: где кончаются её слова, будет не видно, послабления не для неё
    typed = normalize(payload).command is not None
    normalized = normalize(list_commands_to_text(payload))
    if normalized.command is None:
        if normalized.malformed:
            deny(MALFORMED_FIX, payload)
        allow(payload)

    text = flatten(payload)
    if rewrites_policy(normalized.command) or (
            not is_pure_read_only(normalized.command) and policy_write(text)):
        deny(POLICY_FIX, payload)

    try:
        command = _mask_agent_info(normalized.command) if typed else normalized.command
        forbidden = spawns_external_agent(command)
        masked = _mask_message_bodies(command)
        if forbidden and (masked := _mask_stdin_message(masked) if typed else masked) != command:
            forbidden = spawns_external_agent(masked)
    except (RecursionError, MemoryError):
        forbidden = True  # падение сторожа пропустило бы команду
    if forbidden:
        deny(STRAY_AGENT_FIX, payload)

    allow(payload)


if __name__ == "__main__":
    main()
