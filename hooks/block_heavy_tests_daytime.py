#!/usr/bin/env python3
"""Дневной запретный хук против случайных тяжёлых прогонов тестов (Claude, Codex, AGY).

Правило владельца (09.12.2026) и канон `ci-flow.md`:
- В дневное окно [07:00, 23:00) Europe/Paris запрещён запуск полного набора тестов
  репозитория («голый» `pytest`, `python -m pytest`, `pytest tests/`, `npm test`,
  `bun test`, полный `.github/checks/run_tests.py`).
- Разрешены целевые прогоны: конкретный файл/нода (`pytest path/to/test_x.py`,
  `pytest tests/test_x.py::test_fn`), содержательный фильтр (`pytest -k test_foo`),
  `--collect-only`/`--help`/`--version`, а также `run_tests.py --mode fast`.
- В ночное окно [23:00, 07:00) Europe/Paris полные прогоны разрешены.
- `HW_ALLOW_FULL_TESTS=1` принимается ТОЛЬКО из доверенного окружения процесса
  (launcher / ночной раннер), но НЕ из строки команды, написанной агентом.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HOOKS_DIR = Path(__file__).resolve().parent
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

PARIS_TZ = ZoneInfo("Europe/Paris")
DAY_START_HOUR = 7
DAY_END_HOUR = 23
# Дневной предел целевых файлов/узлов pytest за один запуск; больше — только ночью (#866).
MAX_DAY_TEST_TARGETS = 8
# Цели pytest всей команды: несколько запусков через `&&`, `;` или перенос строки складываются.
_COMMAND_TARGETS = [0]


def _too_many_targets(count: int) -> str:
    return (
        "BLOCKED (дневной запрет тяжёлых тестов): слишком много целей pytest за одну команду "
        f"днём — {count} при пределе {MAX_DAY_TEST_TARGETS}.\n"
        f"Разбей на части по {MAX_DAY_TEST_TARGETS} файлов и меньше или запусти ночью."
    )

_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "\n"})
_WRAPPERS = frozenset({"env", "timeout", "nice", "nohup", "time", "command", "stdbuf", "ionice"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_BINS = frozenset({"python", "python3", "python3.11", "python3.12", "python3.13", "py", "uv"})
_PYTEST_OPTS_WITH_ARG = frozenset({
    "-k", "-m", "-o", "-c", "-p", "-n", "-W", "--rootdir", "--basetemp",
    "--ignore", "--ignore-glob", "--deselect", "--junitxml", "--cov",
    "--cov-report", "--cov-fail-under", "--maxfail", "--durations",
    "--tb", "--log-level", "--confcutdir", "--override-ini", "--timeout",
})
_TRIVIAL_K_VALUES = frozenset({"", "*", ".", "test", "tests", "true", "1", "not false"})
_NODE_MANAGERS = frozenset({"npm", "pnpm", "yarn"})
_ALLOW_FLAGS = frozenset({"--help", "-h", "--version", "-V", "--collect-only", "--co"})


def is_daytime(now: datetime | None = None) -> bool:
    """True в дневное окно [07:00, 23:00) по Europe/Paris (учитывает DST)."""
    dt = now.astimezone(PARIS_TZ) if now is not None else datetime.now(PARIS_TZ)
    return DAY_START_HOUR <= dt.hour < DAY_END_HOUR


# Простая команда — только из этих символов (и `$?`). Всё прочее — скобки, `$`, `*`, `?`,
# `[`, `!`, `\\`, обратная кавычка, CR — bash может читать по-своему (подстановки, шаблоны,
# сравнения, heredoc): такие команды не трогаются, и решение остаётся прежним.
_PLAIN_COMMAND_RE = re.compile(r"[A-Za-z0-9_./=:,+@%~#'\" \t\n;&|<>-]*")
_REDIRECT_TARGET_RE = re.compile(r"[A-Za-z0-9_./-]+")
_WORD_END = " \t\n;&|"
# Слово-перенаправление, оставшееся после разбора: `2>&1`, `>&2`, `2>`, `>>log`, `&>out`, `<in`.
_REDIRECT_WORD_RE = re.compile(r"(?:\d?(?:>>|>|<)|&>>|&>)(?:&(?P<fd>\d+)|(?P<target>\S+))?")  # CR для bash — обычный символ слова


def _strip_simple_redirections(command: str) -> str:
    """Убирает простые перенаправления (`> log`, `>> log`, `< in`, `2>&1`, `2>/dev/null`,
    `&> out`) из простой команды: их цель — не аргумент. Если команда не простая или хоть
    одно `<`/`>` вне кавычек не подходит под строгий вид, она возвращается без изменений."""
    if not _PLAIN_COMMAND_RE.fullmatch(command.replace("$?", "")):
        return command
    if any(run != "&>>" for run in re.findall(r"[&|;<>]{3,}", command)):
        return command  # `&&&>`, `>>&` и прочие цепочки операторов — не простой вид
    spans: list[tuple[int, int]] = []
    quote = ""
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote:
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == "#" and (i == 0 or command[i - 1] in " \t\n;&|"):
            # Комментарий до конца строки: `#` в начале слова, как в bash.
            end = command.find("\n", i)
            i = n if end < 0 else end
            continue
        amp_redirect = command.startswith("&>", i) and not (i > 0 and command[i - 1] in "&|")
        if not (ch in "<>" or amp_redirect):  # `&&>x` и `|&>x` — это `&&`/`|&`, затем `>x`
            i += 1
            continue
        start = i
        if ch != "&" and i > 0 and command[i - 1] in "0123456789":
            # номер дескриптора — одна цифра в начале слова
            if i > 1 and command[i - 2] not in _WORD_END:
                return command
            start = i - 1
        elif ch != "&" and i > 0 and command[i - 1] not in _WORD_END:
            return command  # `out>a.py`, `{fd}>x`, `'x'>y` — не простой вид
        op = next((o for o in ("&>>", "&>", ">>", ">&", ">", "<") if command.startswith(o, i)), "")
        j = i + len(op)
        if j < n and command[j] in "<>&|":
            return command  # `>|`, `<>`, `<&`, `>>&` и прочее — не простой вид
        if op == ">&":
            if j >= n or command[j] not in "0123456789":
                return command
            j += 1
        else:
            while j < n and command[j] in " \t":
                j += 1
            m = _REDIRECT_TARGET_RE.match(command, j)
            if not m:
                return command
            j = m.end()
        if j < n and command[j] not in _WORD_END:
            return command  # цель склеена с кавычкой или другим символом
        spans.append((start, j))
        i = j
    if quote:
        return command
    for start, end in reversed(spans):
        command = command[:start] + " " + command[end:]
    return command


def _split_segments(command: str) -> list[list[str]] | None:
    """Делит shell-команду на сегменты с учётом кавычек, inline-комментариев `#` и переводов строк."""
    normalized = command.replace("\\\r\n", " ").replace("\\\n", " ")
    raw_segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(normalized)
    while i < n:
        ch = normalized[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(normalized[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(normalized[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "#" and (not buf or buf[-1] in " \t\r\n;&|"):
            # Комментарий до конца строки; сам \n остаётся разделителем команд.
            while i < n and normalized[i] != "\n":
                i += 1
            continue
        if ch == "&" and ((buf and buf[-1] in "<>") or (i + 1 < n and normalized[i + 1] == ">")):
            buf.append(ch)  # `2>&1`, `>&2`, `&>log`: часть перенаправления, а не `&`-разделитель
            i += 1
            continue
        if ch in ";\n&|":
            seg = "".join(buf)
            if seg.strip():
                raw_segments.append(seg)
            buf = []
            if ch in "&|" and i + 1 < n and normalized[i + 1] == ch:
                i += 2
            else:
                i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf)
    if tail.strip():
        raw_segments.append(tail)

    segments: list[list[str]] = []
    for seg in raw_segments:
        try:
            words = shlex.split(seg, posix=True)
        except ValueError:
            return None
        if words:
            segments.append(words)
    return segments


def _unwrap_command(words: list[str]) -> list[str]:
    """Снимает ведущие присваивания ENV=val и обёртки (env, timeout, nice, nohup, uv run)."""
    i = 0
    n = len(words)
    while i < n:
        tok = words[i]
        if _ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        base = tok.rsplit("/", 1)[-1]
        if base in _WRAPPERS:
            i += 1
            if base == "timeout":
                while i < n and words[i].startswith("-"):
                    if words[i] in ("-s", "-k", "--signal", "--kill-after") and i + 1 < n:
                        i += 2
                    else:
                        i += 1
                if i < n:
                    i += 1  # duration
            elif base == "nice":
                while i < n and words[i].startswith("-"):
                    if words[i] in ("-n", "--adjustment") and i + 1 < n:
                        i += 2
                    else:
                        i += 1
            elif base == "env":
                while i < n and (words[i].startswith("-") or _ENV_ASSIGN_RE.match(words[i])):
                    if words[i] in ("-u", "-C", "--unset", "--chdir") and i + 1 < n:
                        i += 2
                    else:
                        i += 1
            elif base == "stdbuf":
                while i < n and words[i].startswith("-"):
                    i += 1
            continue
        if base == "uv" and i + 1 < n and words[i + 1] == "run":
            i += 2
            while i < n and words[i].startswith("-"):
                i += 1
            continue
        break
    return words[i:]


def _is_specific_py_target(arg: str) -> bool:
    clean = arg.strip()
    if not clean or clean in (".", "./", ".."):
        return False
    if "::" in clean:
        return True
    return clean.endswith(".py")


_K_WORD_RE = re.compile(r"[A-Za-z0-9_\[\]\-.]+")
_K_BROAD_WORDS = frozenset({"test", "tests", "test_", "_test", "tests_"})
_K_MIN_WORD = 4


def _k_narrows(expr: str) -> bool:
    """Выражение -k сужает прогон до немногих тестов (#866): без `not` (отрицание выбирает почти
    всё — `-k "not zzz"` равен полному прогону) и каждое слово выбора — содержательная подстрока
    имени не короче 4 символов, а не общая приставка вроде `test`. Сомнение — не сужает."""
    words = [w.lower() for w in _K_WORD_RE.findall(expr)]
    if not words or "not" in words:
        return False
    terms = [w for w in words if w not in ("and", "or")]
    if not terms:
        return False
    return all(len(w) >= _K_MIN_WORD and w not in _K_BROAD_WORDS and w.lower() not in _TRIVIAL_K_VALUES
               for w in terms)


def _check_pytest_args(args: list[str]) -> str | None:
    if any(a in _ALLOW_FLAGS for a in args):
        return None
    positional: list[str] = []
    k_expr: str | None = None
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            positional.extend(args[i + 1:])
            break
        if a in ("-k",):
            if i + 1 < len(args):
                k_expr = args[i + 1]
                i += 2
                continue
        elif a.startswith("-k="):
            k_expr = a.split("=", 1)[1]
            i += 1
            continue
        elif a.startswith("-k") and len(a) > 2:
            k_expr = a[2:]
            i += 1
            continue
        if a in _PYTEST_OPTS_WITH_ARG:
            i += 2
            continue
        redirect = _REDIRECT_WORD_RE.fullmatch(a)
        if redirect:  # перенаправление не цель; без склеенной цели следующее слово — его цель
            i += 1 if redirect.group("target") or redirect.group("fd") else 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        positional.append(a)
        i += 1

    if positional and all(_is_specific_py_target(p) for p in positional):
        _COMMAND_TARGETS[0] += len(positional)
        if len(positional) > MAX_DAY_TEST_TARGETS:
            return _too_many_targets(len(positional))
        return None
    if k_expr is not None and _k_narrows(k_expr):
        return None
    return (
        "BLOCKED (дневной запрет тяжёлых тестов, [07:00, 23:00) Europe/Paris, ci-flow.md): "
        "полный запуск pytest по всему репозиторию или каталогу днём запрещён — он идёт только ночью.\n"
        "Запусти целевые тесты: `pytest path/to/test_file.py` или `pytest -k <имя_теста>`."
    )


def _check_segment(words: list[str]) -> str | None:
    cmd = _unwrap_command(words)
    if not cmd:
        return None
    exe = cmd[0].rsplit("/", 1)[-1]
    args = cmd[1:]

    # 1. Прямой pytest / py.test / unittest / run_tests.py / run_nightly_tests.py
    if exe in ("pytest", "py.test"):
        return _check_pytest_args(args)
    if exe == "unittest" and (not args or args[0] == "discover"):
        rest = args[1:] if args and args[0] == "discover" else []
        has_filter = any(r in ("-k", "-p") or r.startswith(("-k=", "-p=")) for r in rest)
        if not has_filter:
            return (
                "BLOCKED (дневной запрет тяжёлых тестов): полный `unittest discover` днём запрещён.\n"
                "Укажи конкретный модуль: `python3 -m unittest tests/test_x.py`."
            )
    if exe in ("run_tests.py", "run_nightly_tests.py"):
        return (
            f"BLOCKED (дневной запрет тяжёлых тестов): полный `{exe}` днём запрещён.\n"
            "Используй `python3 .github/checks/run_fast_tests.py` или целевой `pytest path/to/test_file.py`."
        )

    # 2. python -m pytest / python -m unittest discover / python run_tests.py / run_nightly_tests.py
    if exe in _PYTHON_BINS:
        i = 0
        while i < len(args) and args[i].startswith("-") and args[i] not in ("-m", "-c"):
            i += 1
        if i < len(args) and args[i] == "-m" and i + 1 < len(args):
            mod = args[i + 1]
            rest = args[i + 2:]
            if mod == "pytest":
                return _check_pytest_args(rest)
            if mod == "unittest" and (not rest or rest[0] == "discover"):
                sub = rest[1:] if rest and rest[0] == "discover" else []
                has_filter = any(r in ("-k", "-p") or r.startswith(("-k=", "-p=")) for r in sub)
                if not has_filter:
                    return (
                        "BLOCKED (дневной запрет тяжёлых тестов): полный `unittest discover` днём запрещён.\n"
                        "Укажи конкретный модуль: `python3 -m unittest tests/test_x.py`."
                    )
        elif i < len(args) and args[i].rsplit("/", 1)[-1] in ("run_tests.py", "run_nightly_tests.py"):
            script_name = args[i].rsplit("/", 1)[-1]
            return (
                f"BLOCKED (дневной запрет тяжёлых тестов): полный `{script_name}` днём запрещён.\n"
                "Используй `python3 .github/checks/run_fast_tests.py` или целевой `pytest path/to/test_file.py`."
            )

    # 3. npm / pnpm / yarn test (без конкретного файла или фильтра)
    if exe in _NODE_MANAGERS and args:
        is_test = args[0] == "test" or (args[0] == "run" and len(args) > 1 and args[1] == "test")
        if is_test:
            rest = args[2:] if args[0] == "run" else args[1:]
            has_target = any(
                (not r.startswith("-") and r != "--") or r in ("-t", "--grep", "--testNamePattern", "--filter")
                for r in rest
            )
            if not has_target:
                return (
                    f"BLOCKED (дневной запрет тяжёлых тестов): голый `{exe} test` днём запрещён.\n"
                    f"Укажи конкретный файл или фильтр (например, `{exe} test -- path/to/file.test.ts`)."
                )

    # 4. Голый `bun test` без файла/фильтра
    if exe == "bun" and args and args[0] == "test":
        rest = args[1:]
        has_target = any(
            (not r.startswith("-") and r != "--") or r in ("-t", "--test-name-pattern")
            for r in rest
        )
        if not has_target:
            return (
                "BLOCKED (дневной запрет тяжёлых тестов): голый `bun test` днём запрещён.\n"
                "Укажи конкретный тест: `bun test tests/file.test.ts`."
            )

    return None


# Тело heredoc хук проверяет как команды: вставка, где лишь упомянут pytest, тоже запрещается.
_HEREDOC_HINT = (
    "\nЕсли pytest только в тексте heredoc (сообщение коммита, бриф, заметка): запиши текст "
    "в файл отдельным шагом и передай файл (`git commit -F файл`, `--body-file файл`, `--prompt-file файл`)."
)


def check_command(
    command: str,
    *,
    now: datetime | None = None,
    env_allow: bool | None = None,
) -> str | None:
    """Возвращает текст отказа, если команда запускает полный тяжёлый набор тестов днём, иначе None."""
    if not command or not isinstance(command, str):
        return None
    if not is_daytime(now):
        return None
    trusted_allow = (os.environ.get("HW_ALLOW_FULL_TESTS") == "1") if env_allow is None else env_allow
    if trusted_allow:
        return None
    segments = _split_segments(_strip_simple_redirections(command))
    if segments is None:
        return None
    _COMMAND_TARGETS[0] = 0
    for seg in segments:
        reason = _check_segment(seg)
        if reason:
            return reason + (_HEREDOC_HINT if "<<" in command else "")
    if _COMMAND_TARGETS[0] > MAX_DAY_TEST_TARGETS:
        return _too_many_targets(_COMMAND_TARGETS[0])
    return None


def main() -> int:
    from tool_payload import format_pretool_deny, normalize

    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return 0

    normalized = normalize(payload)
    if not normalized.shell or not normalized.command:
        return 0

    reason = check_command(normalized.command)
    if not reason:
        return 0

    response = format_pretool_deny(payload, reason)
    if response is not None:
        print(json.dumps(response, ensure_ascii=False))
        return 0
    sys.stderr.write(reason + "\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
