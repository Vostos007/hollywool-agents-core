#!/usr/bin/env python3
"""hw-m1 — предсдаточная проверка «ошибка чтения ≠ отсутствие» (M1).

Ревью десяти PR ловило одну ошибку: код не смог прочитать внешнее состояние (нет прав,
сбой git/gh, обрезанный ответ) и решил «ничего нет»: `os.path.lexists` дал False на EACCES
(#808), ненулевой код `git rev-list` превратился в ноль возвратов (#869). hw-m1 показывает
автору ДО первого ревью каждое новое чтение внешнего состояния в его изменении (`scan`) и
проверяет декларации поведения при отказе с тестом (`verify`), оставляя квитанцию.

Инвариант M1: любая ошибка получения diff — код 2 и «scan_error», никогда «чтений нет»
с кодом 0. Ошибка чтения ≠ отсутствие.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import stat
import tokenize
import io
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "m1-v1"
PHASE = "before_first_review"
TEXT_LIMIT = 160
FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")
# путь.py::Имя[::имя]: путь от корня репозитория, без «-» в начале, «..», пробелов, «;», «|» и «[»
NODEID_RE = re.compile(r"^(?![-/])(?!.*(?:^|/)\.\.(?:/|::))[^\s;|\[\]\x00-\x1f\x7f]*\.py(::[A-Za-z_][A-Za-z0-9_]*)+$")
DECL_RE = re.compile(r"^M1:\s*(?P<path>.+?):(?P<line>\d+)\s*\|\s*(?P<rest>.+?)\s*$")
HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
SHEBANG_RE = re.compile(r"^#!.*\b(?:sh|bash|dash)\b")

# Чтения внешнего состояния в добавленных строках Python: (метка операции, шаблон).
# Порядок не важен: пересекающиеся совпадения схлопываются в более раннее и длинное
# (os.path.exists поглощает .exists( у того же вызова).
PY_OPERATIONS: tuple[tuple[str | None, re.Pattern[str]], ...] = (
    ("os.path.exists", re.compile(r"(?<!\w)os\.path\.exists\b")),
    ("os.path.lexists", re.compile(r"(?<!\w)os\.path\.lexists\b")),
    ("os.path.isfile", re.compile(r"(?<!\w)os\.path\.isfile\b")),
    ("os.path.isdir", re.compile(r"(?<!\w)os\.path\.isdir\b")),
    ("os.path.islink", re.compile(r"(?<!\w)os\.path\.islink\b")),
    ("os.access", re.compile(r"(?<!\w)os\.access\b")),
    ("os.walk", re.compile(r"(?<!\w)os\.walk\b")),
    ("os.path.getsize", re.compile(r"(?<!\w)os\.path\.getsize\b")),
    ("os.listdir", re.compile(r"(?<!\w)os\.listdir\b")),
    ("os.scandir", re.compile(r"(?<!\w)os\.scandir\b")),
    ("os.stat", re.compile(r"(?<!\w)os\.stat\b")),
    ("os.lstat", re.compile(r"(?<!\w)os\.lstat\b")),
    ("Path.stat", re.compile(r"\.stat\(")),
    ("Path.exists", re.compile(r"\.exists\(")),
    ("Path.is_file", re.compile(r"\.is_file\(")),
    ("Path.is_dir", re.compile(r"\.is_dir\(")),
    ("read_text", re.compile(r"\.read_text\(")),
    ("read_bytes", re.compile(r"\.read_bytes\(")),
    ("iterdir", re.compile(r"\.iterdir\(")),
    ("glob", re.compile(r"(?<!\w)[ri]?glob\(")),
    ("open", re.compile(r"(?<!\w)open\(")),
    ("json.load", re.compile(r"(?<!\w)json\.load\(")),
    ("subprocess.run", re.compile(r"(?<!\w)subprocess\.run\b")),
    ("subprocess.check_output", re.compile(r"(?<!\w)subprocess\.check_output\b")),
    ("subprocess.Popen", re.compile(r"(?<!\w)subprocess\.Popen\b")),
    ("subprocess.call", re.compile(r"(?<!\w)subprocess\.call\b")),
    ("shutil.which", re.compile(r"(?<!\w)shutil\.which\b")),
)

# Операции, которые при отказе доступа не бросают исключение, а отвечают «нет» или пустым
# списком (проверено на Python 3.13): except вокруг них отказ не увидит.
HIDES_ERROR = frozenset({"glob", "os.walk", "os.access", "os.path.exists", "os.path.lexists",
                         "os.path.isfile", "os.path.isdir", "os.path.islink"})
HIDES_ERROR_HINT = ("{n} из них молча прячут отказ доступа: вместо ошибки вернут «нет» или пусто, "
                    "except не сработает. Возьми os.stat (для ссылок os.lstat), os.scandir или "
                    "Path.iterdir, у os.walk задай onerror, а в тесте отними права у каталога "
                    "(не под root) и проверь ответ")

# Чтения в добавленных строках shell: вызовы git/gh/cat/stat/ls, проверки test/[ и read <.
SHELL_OPERATIONS: tuple[tuple[str | None, re.Pattern[str]], ...] = (
    ("git", re.compile(r"(?<![\w.-])git(?![\w.-])")),
    ("gh", re.compile(r"(?<![\w.-])gh(?![\w.-])")),
    ("cat", re.compile(r"(?<![\w.-])cat(?![\w.-])")),
    ("stat", re.compile(r"(?<![\w.-])stat(?![\w.-])")),
    ("ls", re.compile(r"(?<![\w.-])ls(?![\w.-])")),
    (None, re.compile(r"(?<![\w.-])test\s+(?:!\s+)?-[efdsrL]\b")),
    (None, re.compile(r"\[\[?\s*(?:!\s+)?-[efdsrL]\b")),
    ("read", re.compile(r"(?<![\w.-])read\b[^;|&]*<")),
)


class ToolError(Exception):
    """Ошибка инструмента (код 2): git/diff не получен, нет base, нечитаемый FILE."""


def _git_argv(*args: str) -> list[str]:
    """Argv каждого git-вызова: без внешних помощников и replace-ссылок (как hw-review)."""
    return ["git", "-c", "core.fsmonitor=false", "--no-replace-objects", *args]


# Переменные, меняющие смысл pathspec (:(literal) стал бы частью имени → «0 чтений»).
_PATHSPEC_ENV = ("GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS",
                 "GIT_ICASE_PATHSPECS")


def _git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _PATHSPEC_ENV}


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(_git_argv(*args), cwd=repo, capture_output=True, env=_git_env())
    except OSError as exc:
        raise ToolError(f"git {' '.join(args[:2])}: {exc}") from exc


def _decode(data: bytes) -> str:
    # surrogateescape: путь с не-UTF-8 байтами проходит путьспеком обратно в git без искажения
    return data.decode("utf-8", "surrogateescape")


_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _exact_path(path: str) -> str:
    """Путь для ключа декларации и JSON: без потерь (не-UTF-8 байты — \\xNN), управляющие знаки
    остаются собой и экранируются только при печати. Разные имена — разные ключи."""
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def _sanitize(text: str) -> str:
    """Для вывода: суррогаты → U+FFFD, управляющие знаки (ESC, перевод строки и т. п.) → \\xNN,
    чтобы имя файла или строка декларации не управляли терминалом и не подделывали строки отчёта."""
    text = text.encode("utf-8", "replace").decode("utf-8")
    return _CONTROL_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}" if ord(m.group(0)) < 256
                           else f"\\u{ord(m.group(0)):04x}", text)


def _resolve_commit(repo: Path, ref: str, what: str) -> str:
    proc = _run_git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
    sha = _decode(proc.stdout).strip()
    if proc.returncode != 0 or not FULL_SHA_RE.fullmatch(sha):
        detail = _sanitize(_decode(proc.stderr).strip())[:160] or "нет вывода"
        raise ToolError(f"нет {what}: git rev-parse --verify -q {ref}^{{commit}}: {detail}")
    return sha


def _changed_files(repo: Path, base_sha: str, head_sha: str, worktree: bool) -> list[tuple[str, str]]:
    """(статус, новый путь) по `--name-status -z`; у D добавленных строк нет."""
    args = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--name-status", "-z"]
    args.append(base_sha if worktree else f"{base_sha}...{head_sha}")
    proc = _run_git(repo, *args)
    if proc.returncode != 0:
        raise ToolError(f"git diff --name-status: {_sanitize(_decode(proc.stderr).strip())[:160]}")
    parts = _decode(proc.stdout).split("\0")
    files, i = [], 0
    while i < len(parts):
        status = parts[i]
        if not status:
            i += 1
            continue
        if len(parts) <= i + 1 or (status[0] in "CR" and len(parts) <= i + 2):
            raise ToolError("git diff --name-status: неожиданный формат вывода")
        files.append((status[0], parts[i + 2] if status[0] in "CR" else parts[i + 1]))
        i += 3 if status[0] in "CR" else 2
    return files


def _parse_added(diff_text: str) -> list[tuple[int, str]]:
    """Добавленные строки diff как (номер строки в новой версии, текст без «+»). Hunk читается
    по счётчикам из заголовка «@@ -a,b +c,d @@», поэтому добавленная строка «++ x» (в diff —
    «+++ x») не принимается за заголовок файла и не обрывает hunk."""
    added: list[tuple[int, str]] = []
    old_left = new_left = 0
    new_lineno = 0
    lines = diff_text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # завершающий перевод строки diff — не строка контекста
    for line in lines:
        if old_left > 0 or new_left > 0:
            if line.startswith("+"):
                added.append((new_lineno, line[1:]))
                new_lineno += 1
                new_left -= 1
            elif line.startswith("-"):
                old_left -= 1
            elif line.startswith("\\"):
                continue
            elif not line.startswith(" "):
                raise ToolError("git diff: строка hunk без префикса (оборван?)")
            else:
                new_lineno += 1
                old_left -= 1
                new_left -= 1
            continue
        if line.startswith("@@"):
            match = HUNK_RE.match(line)
            if not match:
                raise ToolError("git diff: заголовок hunk не разобран")
            old_left = int(match.group(1)) if match.group(1) is not None else 1
            new_lineno = int(match.group(2))
            new_left = int(match.group(3)) if match.group(3) is not None else 1
        elif line.startswith("\\"):
            continue  # «\ No newline at end of file» после hunk
    if old_left > 0 or new_left > 0:
        raise ToolError("git diff: hunk оборван")
    return added


def _added_lines(repo: Path, base_sha: str, head_sha: str, path: str, worktree: bool) -> list[tuple[int, str]]:
    # --text: атрибут -diff и core.bigFileThreshold не превращают исходник в «Binary files»
    args = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--text"]
    args.append(base_sha if worktree else f"{base_sha}...{head_sha}")
    args += ["--", f":(literal){path}"]
    proc = _run_git(repo, *args)
    if proc.returncode != 0:
        raise ToolError(f"git diff -- {_sanitize(path)}: {_sanitize(_decode(proc.stderr).strip())[:160]}")
    text = _decode(proc.stdout)
    if re.search(r"^(?:Binary files .* differ|GIT binary patch)$", text, re.M):
        raise ToolError(f"git diff -- {_sanitize(path)}: двоичный diff исходника, строки не видны")
    return _parse_added(text)


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    return "tests" in parts[:-1] or (parts[-1].startswith("test_") and parts[-1].endswith(".py"))


PY_SHEBANG_RE = re.compile(r"^#!.*\bpython[0-9.]*\b")


def _file_kind(repo: Path, head_sha: str, path: str, worktree: bool) -> str | None:
    """«py» | «sh» | None по ПРОВЕРЯЕМОЙ версии: *.py, *.sh и bin/* по shebang (sh/bash/python)."""
    if _is_test_path(path):
        return None
    if path.endswith(".py"):
        return "py"
    if path.endswith(".sh"):
        return "sh"
    if path.startswith("bin/"):
        first = _file_text(repo, head_sha, path, worktree).split("\n", 1)[0]
        if PY_SHEBANG_RE.match(first):
            return "py"
        if SHEBANG_RE.match(first):
            return "sh"
    return None


def _line_operations(kind: str, text: str) -> list[str]:
    """Операции чтения в одной строке; пересекающиеся совпадения схлопываются."""
    table = PY_OPERATIONS if kind == "py" else SHELL_OPERATIONS
    matches = []
    for label, pattern in table:
        for m in pattern.finditer(text):
            matches.append((m.start(), -m.end(), label or m.group(0)))
    matches.sort(key=lambda item: (item[0], item[1]))
    kept: list[str] = []
    spans: list[tuple[int, int]] = []
    for start, neg_end, label in matches:
        end = -neg_end
        if any(start < e and s < end for s, e in spans):
            continue
        if label not in kept:
            kept.append(label)
        spans.append((start, end))
    return kept


def _is_comment(text: str) -> bool:
    return text.lstrip().startswith("#")


def _file_text(repo: Path, head_sha: str, path: str, worktree: bool) -> str:
    """Новая версия файла: из коммита head или из рабочей копии. Ошибка — ToolError, не пусто."""
    if worktree:
        try:
            return (repo / path).read_bytes().decode("utf-8", "replace")
        except OSError as exc:
            raise ToolError(f"файл {_sanitize(path)} нечитаем: {exc}") from exc
    return _head_text(repo, head_sha, path)


def _head_text(repo: Path, head_sha: str, path: str) -> str:
    proc = _run_git(repo, "cat-file", "blob", f"{head_sha}:{path}")
    if proc.returncode != 0:
        raise ToolError(f"git cat-file {_sanitize(path)}: {_sanitize(_decode(proc.stderr).strip())[:160]}")
    return proc.stdout.decode("utf-8", "replace")


def _py_code_lines(source: str) -> dict[int, str] | None:
    """Строки Python без строковых литералов и комментариев (документация и метки таблиц не
    считаются чтением). None, если токенизация не удалась: тогда берётся сырая строка."""
    lines = source.split("\n")  # как git и tokenize: \f, \v, \x1c и т. п. — не конец строки
    chars = [list(line) for line in lines]
    blank = {tokenize.STRING, tokenize.COMMENT}
    blank |= {getattr(tokenize, name) for name in ("FSTRING_MIDDLE",) if hasattr(tokenize, name)}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type not in blank:
                continue
            (srow, scol), (erow, ecol) = tok.start, tok.end
            for row in range(srow, erow + 1):
                if row - 1 >= len(chars):
                    break
                line = chars[row - 1]
                start = scol if row == srow else 0
                end = ecol if row == erow else len(line)
                for col in range(start, min(end, len(line))):
                    line[col] = " "
    except (tokenize.TokenError, SyntaxError, IndentationError, ValueError):
        return None
    return {i + 1: "".join(line) for i, line in enumerate(chars)}


def _scan_reads(repo: Path, base_sha: str, head_sha: str, worktree: bool) -> list[dict]:
    reads: list[dict] = []
    for status, path in _changed_files(repo, base_sha, head_sha, worktree):
        if status == "D":
            continue
        kind = _file_kind(repo, head_sha, path, worktree)
        if kind is None:
            continue
        added = _added_lines(repo, base_sha, head_sha, path, worktree)
        code = _py_code_lines(_file_text(repo, head_sha, path, worktree)) if kind == "py" and added else None
        for lineno, text in added:
            if _is_comment(text):
                continue
            probe = code.get(lineno, text) if code is not None else text
            for operation in _line_operations(kind, probe):
                reads.append({"file": _exact_path(path), "line": lineno,
                              "operation": operation, "text": _sanitize(text)[:TEXT_LIMIT]})
    reads.sort(key=lambda r: (r["file"], r["line"], r["operation"]))
    return reads


def _read_decl(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolError(f"decl FILE нечитаем: {path}: {exc}") from exc


def _parse_decl(text: str) -> dict[tuple[str, int], dict]:
    """{(путь, строка): {kind: not_applicable|tested, ...}}; мусорная строка M1: — ошибка."""
    decls: dict[tuple[str, int], dict] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or not line.startswith("M1:"):
            continue
        match = DECL_RE.match(line)
        if not match:
            raise ToolError(f"строка декларации не разобрана: {_sanitize(raw[:TEXT_LIMIT])}")
        path, lineno, rest = match.group("path").strip(), int(match.group("line")), match.group("rest")
        if rest.startswith("not_applicable:"):
            reason = rest.split(":", 1)[1].strip()
            if not reason:
                raise ToolError(f"not_applicable без причины: {_sanitize(raw[:TEXT_LIMIT])}")
            decls[(path, lineno)] = {"kind": "not_applicable", "on_error": reason}
            continue
        behavior, sep, nodeid = rest.partition("|")
        if not sep or not behavior.strip() or not nodeid.strip():
            raise ToolError(f"строка без «| поведение | nodeid» или «not_applicable:»: {_sanitize(raw[:TEXT_LIMIT])}")
        decls[(path, lineno)] = {"kind": "tested", "on_error": behavior.strip(), "nodeid": nodeid.strip()}
    return decls


def _nodeid_ok(repo: Path, head_sha: str, nodeid: str, worktree: bool) -> bool:
    """nodeid существует в проверяемой версии: файл отслеживается Git (обычный файл, не симлинк),
    путь класс::…::функция целиком совпадает с деревом AST. Тест hw-m1 не запускает и его
    исполнение не доказывает: CI выбирает тесты по затронутому коду, автор запускает их сам."""
    if not NODEID_RE.fullmatch(nodeid):
        return False
    path_part, *names = nodeid.split("::")
    # рабочая копия — по индексу (в т. ч. добавленный, но не закоммиченный тест), коммит — по дереву
    listing = (_run_git(repo, "ls-files", "-s", "-z", "--", f":(literal){path_part}") if worktree
               else _run_git(repo, "ls-tree", "-z", head_sha, "--", f":(literal){path_part}"))
    if listing.returncode != 0:
        raise ToolError(f"git ls-tree/ls-files {_sanitize(path_part)}: {_sanitize(_decode(listing.stderr).strip())[:160]}")
    entry = _decode(listing.stdout).split("\0")[0]
    if not entry or entry.split(" ", 1)[0] not in ("100644", "100755") or not entry.endswith("\t" + path_part):
        return False
    if worktree and entry.split("\t", 1)[0].split(" ")[2:] != ["0"]:
        return False  # конфликт слияния (stage 1–3): версии теста ещё нет
    # текст — тот же объект, что назвал ls-files/ls-tree, из базы объектов Git: диск рабочей
    # копии не читается (подмена файла, каталога или корня ссылкой, FIFO и гонки не влияют)
    oid = entry.split("\t", 1)[0].split(" ")[1] if worktree else f"{head_sha}:{path_part}"
    blob = _run_git(repo, "cat-file", "blob", oid)
    if blob.returncode != 0:
        raise ToolError(f"git cat-file {_sanitize(path_part)}: {_sanitize(_decode(blob.stderr).strip())[:160]}")
    try:
        tree = ast.parse(blob.stdout)  # байты: Python сам учтёт объявленную кодировку
    except (SyntaxError, ValueError):
        return False
    # только то, что pytest соберёт по умолчанию: test_*.py / *_test.py, классы Test*, функции test*
    base = path_part.rsplit("/", 1)[-1]
    if not (base.startswith("test_") or base.endswith("_test.py")):
        return False
    if not names[-1].startswith("test") or any(not n.startswith("Test") for n in names[:-1]):
        return False
    body = tree.body
    for name in names[:-1]:
        cls = next((n for n in body if isinstance(n, ast.ClassDef) and n.name == name), None)
        if cls is None:
            return False
        if any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in ("__init__", "__new__")
               for n in cls.body):
            return False  # pytest не собирает класс с собственным __init__/__new__
        body = cls.body
    return any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == names[-1] for n in body)


def _toplevel(repo: Path) -> Path:
    """Пути diff идут от корня репозитория: подкаталог в --repo иначе дал бы «0 чтений»."""
    proc = _run_git(repo, "rev-parse", "--show-toplevel")
    top = _decode(proc.stdout).strip()
    if proc.returncode != 0 or not top:
        raise ToolError(f"не репозиторий Git: {_sanitize(str(repo))}: "
                        f"{_sanitize(_decode(proc.stderr).strip())[:160]}")
    return Path(top)


def _state_root() -> Path:
    env = os.environ.get("XDG_STATE_HOME")
    return Path(env) if env else Path.home() / ".local" / "state"


def _repo_name(repo: Path) -> str:
    proc = _run_git(repo, "rev-parse", "--show-toplevel")
    if proc.returncode != 0:
        raise ToolError(f"git rev-parse --show-toplevel: {_sanitize(_decode(proc.stderr).strip())[:160]}")
    top = Path(_decode(proc.stdout).strip())
    return top.name or str(repo)


def _build_receipt(base_sha: str | None, head_sha: str, scan: str, reads: list[dict]) -> dict:
    return {
        "schema": SCHEMA,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "scanner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "phase": PHASE,
        "scan": scan,
        "reads": reads,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def _write_receipt(repo: Path, receipt: dict) -> Path:
    """Атомарно (tmp + os.replace) в $XDG_STATE_HOME/hw-m1/<repo>/<head-sha>.json, каталоги 0o700."""
    root = _state_root() / "hw-m1"
    target_dir = root / _repo_name(repo)
    for index, level in enumerate((root.parent, root, target_dir)):
        try:
            if index == 0:
                level.mkdir(parents=True, exist_ok=True)  # общий XDG_STATE_HOME: права не трогаем
                continue
            old_umask = os.umask(0o077)  # каталог сразу 0700, без окна 0777 при umask 000
            try:
                os.mkdir(level, 0o700)
            except FileExistsError:
                pass
            finally:
                os.umask(old_umask)
            info = os.lstat(level)
            if not stat.S_ISDIR(info.st_mode):  # ссылка или файл вместо каталога — отказ
                raise ToolError(f"каталог квитанции {_sanitize(str(level))}: не каталог (ссылка?)")
            if stat.S_IMODE(info.st_mode) != 0o700:
                os.chmod(level, 0o700)
        except OSError as exc:
            raise ToolError(f"каталог квитанции {_sanitize(str(level))}: {exc}") from exc
    payload = json.dumps(receipt, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    path = target_dir / f"{receipt['head_sha']}.json"
    fd, tmp = tempfile.mkstemp(dir=target_dir, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise ToolError(f"квитанция {path}: {exc}") from exc
    return path


def _print_scan_error(args: argparse.Namespace, error: ToolError, receipt: dict | None) -> None:
    print(f"scan_error: {_sanitize(str(error))}", file=sys.stderr)
    if args.json:
        payload = receipt if receipt is not None else {"scan": "scan_error", "error": _sanitize(str(error))}
        print(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True))


def _hiding_mark(read: dict) -> str:
    return " · ПРЯЧЕТ ОТКАЗ" if _hides_error(read) else ""


def _hides_error(read: dict) -> bool:
    return read["operation"] in HIDES_ERROR and read.get("disposition") != "not_applicable"


def _print_hiding_hint(reads: list[dict]) -> None:
    """Предупреждение для людей; на код выхода и квитанцию не влияет."""
    if n := sum(map(_hides_error, reads)):
        print("внимание: " + HIDES_ERROR_HINT.format(n=n))


def _cmd_scan(args: argparse.Namespace) -> int:
    head_sha = "worktree" if args.worktree else _resolve_commit(args.repo, args.head or "HEAD", "head")
    base_sha = _resolve_commit(args.repo, args.base, "base")
    reads = _scan_reads(args.repo, base_sha, head_sha, args.worktree)
    if args.json:
        print(json.dumps({"scan": "ok", "base_sha": base_sha, "head_sha": head_sha, "reads": reads,
                          "hides_error": sum(map(_hides_error, reads))},
                         ensure_ascii=False, indent=1, sort_keys=True))
    else:
        for read in reads:
            print(f"{_sanitize(read['file'])}:{read['line']} · {read['operation']}{_hiding_mark(read)} · {read['text']}")
        print(f"чтений внешнего состояния: {len(reads)}")
        _print_hiding_hint(reads)
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    repo = args.repo
    head_sha = "worktree" if args.worktree else _resolve_commit(repo, args.head or "HEAD", "head")
    base_sha: str | None = None
    try:
        base_sha = _resolve_commit(repo, args.base, "base")
        reads = _scan_reads(repo, base_sha, head_sha, args.worktree)
    except ToolError as exc:
        receipt = None
        if head_sha != "worktree":
            receipt = _build_receipt(base_sha, head_sha, "scan_error", [])
            try:
                _write_receipt(repo, receipt)
            except ToolError as write_error:
                print(f"квитанция не записана: {write_error}", file=sys.stderr)
                receipt = None
        _print_scan_error(args, exc, receipt)
        return 2

    decls = _parse_decl(_read_decl(args.decl))

    static: dict[str, str] = {}
    for read in reads:
        decl = decls.get((read["file"], read["line"]))
        if decl and decl["kind"] == "tested" and decl["nodeid"] not in static:
            ok = _nodeid_ok(repo, head_sha, decl["nodeid"], args.worktree)
            static[decl["nodeid"]] = "declared" if ok else "invalid_nodeid"
    records: list[dict] = []
    for read in reads:
        decl = decls.get((read["file"], read["line"]))
        base = {"file": read["file"], "line": read["line"], "operation": read["operation"]}
        if decl is None:
            records.append({**base, "disposition": "missing", "on_error": None,
                            "nodeid": None, "test_outcome": "none"})
        elif decl["kind"] == "not_applicable":
            records.append({**base, "disposition": "not_applicable", "on_error": decl["on_error"],
                            "nodeid": None, "test_outcome": "none"})
        else:
            records.append({**base, "disposition": "tested", "on_error": decl["on_error"],
                            "nodeid": decl["nodeid"], "test_outcome": static[decl["nodeid"]]})

    counts = {
        key: sum(1 for r in records if r["disposition"] == key)
        for key in ("missing", "not_applicable", "tested")
    }
    counts["invalid_nodeid"] = sum(1 for r in records if r["test_outcome"] == "invalid_nodeid")
    code = 1 if (counts["missing"] or counts["invalid_nodeid"]) else 0

    receipt = _build_receipt(base_sha, head_sha, "ok", records)
    receipt_path = None
    if head_sha != "worktree":
        receipt_path = _write_receipt(repo, receipt)

    if args.json:
        print(json.dumps(receipt, ensure_ascii=False, indent=1, sort_keys=True))
    else:
        for r in records:
            line = f"{_sanitize(r['file'])}:{r['line']} · {r['operation']}{_hiding_mark(r)} · {r['disposition']}"
            if r["nodeid"]:
                line += f" · {_sanitize(r['nodeid'])} · {r['test_outcome']}"
            print(line)
        print(f"итого: {len(records)} чтений; missing {counts['missing']}; "
              f"not_applicable {counts['not_applicable']}; "
              f"invalid_nodeid {counts['invalid_nodeid']}")
        _print_hiding_hint(records)
        if counts["tested"]:
            print("тесты не запускались: hw-m1 проверяет только, что они есть в этой версии; "
                  "запусти их сам — CI выбирает тесты по затронутому коду и может их пропустить")
        if receipt_path:
            print(f"квитанция: {_sanitize(str(receipt_path))}")
    return code


def _add_diff_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", required=True, type=Path, help="путь к репозиторию Git")
    parser.add_argument("--base", default="origin/main",
                        help="базовый коммит (по умолчанию origin/main)")
    parser.add_argument("--head", default=None, metavar="REF", help="верхний коммит (по умолчанию HEAD)")
    parser.add_argument("--worktree", action="store_true",
                        help="diff base против рабочей копии (квитанция не пишется; "
                             "неотслеживаемые файлы не видны)")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hw-m1",
        description="Предсдаточная проверка «ошибка чтения ≠ отсутствие»: показать каждое новое "
                    "чтение внешнего состояния в изменении и проверить, что для каждого указано "
                    "поведение при отказе и существующий в этой версии тест (запуск не проверяется). Выход: 0 — "
                    "всё покрыто (или чтений нет); 1 — непокрыто или nodeid нет в версии; "
                    "2 — ошибка инструмента.")
    sub = parser.add_subparsers(dest="command", required=True)
    scan_p = sub.add_parser("scan", help="перечислить новые чтения внешнего состояния в diff")
    _add_diff_args(scan_p)
    scan_p.add_argument("--json", action="store_true", help="вывод в JSON")
    verify_p = sub.add_parser("verify", help="сверить декларации M1: и написать квитанцию")
    _add_diff_args(verify_p)
    verify_p.add_argument("--decl", required=True, type=Path, metavar="FILE",
                          help="файл со строками «M1: <файл>:<строка> | <поведение при отказе> | "
                               "<pytest nodeid>» или «M1: <файл>:<строка> | not_applicable: <причина>»")
    verify_p.add_argument("--json", action="store_true", help="напечатать квитанцию в JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.worktree and args.head:
        parser.error("--head и --worktree несовместимы")
    try:
        args.repo = _toplevel(args.repo)
        return _cmd_scan(args) if args.command == "scan" else _cmd_verify(args)
    except ToolError as exc:
        _print_scan_error(args, exc, None)
        return 2
    except OSError as exc:
        print(f"scan_error: {_sanitize(str(exc))}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
