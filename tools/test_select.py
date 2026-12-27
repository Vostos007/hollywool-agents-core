#!/usr/bin/env python3
"""Выбор тестов по изменённым файлам (example-agents, аудит П10).

Статическая карта репозитория: без исполнения кода репозитория, без сети и часов;
один и тот же вход даёт один и тот же выход. Тест затронут, если он изменён сам,
транзитивно импортирует изменённый модуль или читает изменённый файл по литералу
пути (каталог целиком — если обходит его glob/walk или передаёт куда-то целиком),
дойти до него может и через фикстуры: тест просит фикстуру по имени в своём тексте,
фикстура — в своём, общая часть conftest (autouse-фикстура, pytestmark) — в своём.
Ищутся они как в pytest: цепочка conftest от каталога теста вверх до корня, ближайшее
определение побеждает; зависимости фикстуры — по цепочке теста, а не её conftest;
имя, запрошенное, пока исполняется одноимённая фикстура (def inner(inner)), — это
определение на уровень выше неё.

Отказ закрыт. Всё, чего карта не понимает, не пропадает молча:
* изменён файл, меняющий запуск или проверки всего набора (conftest.py,
  pytest.ini, pyproject.toml, .github/, manifest.yaml, ci_classes.txt), файл
  удалён или у него нет статического читателя — full (весь набор) с причиной
  в why_full;
* в карте теста есть неразрешённое (относительный импорт за пределами
  репозитория, динамический импорт, exec вычисляемого кода, ошибка разбора) —
  тест выбирается при любом изменении: неразрешённое может быть чем угодно,
  но только в карте этого теста, а не во всём наборе;
* путь к файлу, модулю или коду вычисляется (Path(переменная), open(f-строка),
  os.listdir(параметр), os.path.join(x, y), python -m с переменной, модуль из
  файла, sh с переменным скриптом) — тоже неразрешённое. Операнд заведомо путь,
  а известного основания и литерала, называющего файл или каталог, в нём нет:
  карта не отбрасывает его молча.
  Запрещено, пока не доказано: значение с местом — это литерал; имя известного
  основания (ROOT из __file__, tmp_path, tempfile, Path.home()) с любым хвостом;
  имя, связанное такими значениями; аргументы вызовов помощника этого файла;
  return функции или фикстуры этого файла. Всё прочее — источник, которого
  карте не видно: os.environ, sys.argv, sys.path, содержимое файла, атрибут или
  срез чужого объекта, вызов чужой функции, форматирование, параметр, значение
  которого неизвестно (фикстура conftest или плагина, параметр хука).
  Литеральный хвост при неизвестном основании — не вычисляемый путь: хвост
  опознаётся по имени, но только целый каталог или файл; обрывок имени
  (fixtures/case_ + переменная) не называет ничего — это неразрешённое.
  Смотрится только код тестов (тесты, их помощники,
  conftest): модуль репозитория под тестом получает пути параметрами и
  окружением, и их показывают тесты.
Селектор только советует: обязательный CI (.github/checks/run_tests.py) гоняет
весь набор без карты — лишь подключает этот файл плагином (-p), и тот пишет отчёт
упавших в фиксированное место RUNNER_TEMP с отметкой прогона (run_id, run_attempt);
что выбрал бы селектор, считает после прогона отдельный workflow test-select-shadow.yml
(.github/checks/observe_test_select.py, observe), получив отчёт артефактом.

    python3 tools/test_select.py --base origin/main
    python3 tools/test_select.py --path tools/hw_ci.py tests/test_hw_ci.py
"""
from __future__ import annotations

import argparse
import ast
import gc
import json
import os
import pathlib
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field

# Те же семь каталогов, что гоняет .github/checks/run_tests.py; равенство закреплено в tests/test_test_select.py.
TEST_DIRS = ("install/tests", "orchestration/tests", "tests", "tools/tests", "tools/hw-run/tests", "tools/memory/tests", "tools/scanner")
# Меняют запуск или проверки всего набора — читателей не ищем.
FULL_NAMES = frozenset({"conftest.py", "pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg",
                        "manifest.yaml", "manifest.private.yaml", "ci_classes.txt"})
FULL_PREFIXES = (".github/",)
TEST, PY, OTHER = "test", "python", "other"

_PASS = frozenset({"str", "Path", "fspath", "abspath", "realpath", "normpath", "expanduser",
                   "resolve", "absolute"})
_ITERATE = frozenset({"glob", "rglob", "iterdir", "walk", "listdir", "scandir", "copytree", "rmtree"})
# Операнд здесь заведомо путь: конструктор — аргумент, метод — получатель, функция — первый аргумент.
_CONSTRUCT = frozenset({"Path", "PurePath", "PosixPath", "WindowsPath", "fspath"})
_PATH_METHODS = frozenset({
    "open", "read_text", "read_bytes", "write_text", "write_bytes", "exists", "is_file", "is_dir", "is_symlink",
    "stat", "lstat", "samefile", "glob", "rglob", "iterdir", "walk", "mkdir", "rmdir", "unlink", "touch", "chmod",
    "expanduser", "resolve", "absolute", "with_name", "with_suffix", "relative_to", "as_posix", "as_uri",
    "readlink", "symlink_to", "hardlink_to",
})
_OS_FILES = frozenset({
    "listdir", "scandir", "walk", "stat", "lstat", "remove", "unlink", "mkdir", "makedirs", "rmdir", "removedirs",
    "rename", "renames", "replace", "chmod", "chown", "link", "symlink", "readlink", "truncate", "utime", "chdir",
})
_FILE_MODULES = frozenset({"shutil", "filecmp", "glob"})
_TMP_FIXTURES = ("tmp_path", "tmp_path_factory", "tmpdir", "tmpdir_factory")  # временный каталог pytest — вне карты
_OUTSIDE = "outside"
_SCRIPT_OPTS = frozenset({"-W", "-X", "-Q"})  # опции python со значением в отдельном элементе списка
_SOURCE_ATTRS = frozenset({"environ", "argv"})  # os.environ, sys.argv: значение задаётся снаружи
_VIEWS = frozenset({"sorted", "list", "reversed", "set", "tuple", "next", "iter", "copy", "filter"})
# Результат вызова так же чист, как получатель и аргументы: функция пути, обход каталога, представление,
# срез строки. Чтение файла (read_text, open) сюда не входит: содержимое — источник, которого карте не видно.
_PATH_API = _PASS | _CONSTRUCT | _ITERATE | _VIEWS | frozenset({
    "join", "joinpath", "split", "rsplit", "strip", "lstrip", "rstrip", "relative_to", "with_name", "with_suffix",
    "as_posix", "as_uri", "basename", "readlink"})
_CODE_FLAG = re.compile(r"-\w*c")  # -c, -lc, -ec: дальше код
_OUTSIDE_MODULES = frozenset({"tempfile"})  # их результат — временный каталог, вне карты
_PATH_ATTRS = frozenset({"parent", "parents", "name", "stem", "suffix"})  # путь или его кусок: как сам x
# Именованные аргументы вызовов пути, которые путём не бывают; прочие (dir, root_dir, src, dst, other) — проверяем
_NOT_PATH_KW = frozenset({
    "key", "reverse", "topdown", "onerror", "follow_symlinks", "dirs_exist_ok", "copy_function", "ignore",
    "ignore_dangling_symlinks", "copy_metadata", "times", "ns", "dir_fd", "mode", "encoding", "errors",
    "newline", "buffering", "format",
})
_KEEPS_RETURN = frozenset({"fixture", "staticmethod", "classmethod", "lru_cache", "cache", "wraps", "mark"})
# Фикстуры pytest — объекты, не путь; остальное (фикстура conftest или плагина, параметр хука) карте не видно
_PYTEST_OBJECTS = frozenset({
    "request", "monkeypatch", "capsys", "capfd", "caplog", "recwarn", "pytestconfig", "cache", "record_property",
    "capsysbinary", "capfdbinary", "pytester", "testdir",
})
_FUNC = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_MODULE = 0  # область имён уровня модуля
_CLEAN, _OPAQUE = object(), object()
# Строковые операции, вывод и сериализация: путь в них — текст, каталог не читается.
_TEXT_CALLS = frozenset({
    "startswith", "endswith", "find", "rfind", "index", "rindex", "count", "replace", "split", "rsplit",
    "splitlines", "strip", "lstrip", "rstrip", "join", "format", "format_map", "encode", "decode", "lower",
    "upper", "title", "casefold", "zfill", "rjust", "ljust", "center", "expandtabs", "match", "fullmatch",
    "search", "sub", "subn", "findall", "finditer", "escape", "print", "info", "debug", "warning", "error",
    "write", "writelines", "dumps", "dump", "repr", "len", "sorted", "set", "list", "tuple", "bool", "hash",
})
_DYNAMIC = frozenset({"__import__", "import_module", "find_spec", "run_module"})  # имя модуля — первый аргумент
_FILE_LOADERS = {"run_path": 0, "spec_from_file_location": 1, "SourceFileLoader": 1, "SourcelessFileLoader": 1,
                 "ExtensionFileLoader": 1}  # модуль из файла: путь — аргумент с этим номером
_EVAL = "eval"
_EXEC = "exec"
_PY_SHEBANG = re.compile(rb"^#!\s*\S*python")
_PYTHON_EXE = re.compile(r"(?:.*/)?python[\d.]*")
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})  # тоже интерпретатор: первый аргумент — скрипт
_NOT_PATH = frozenset("{}<>|\"'`$\\")
_MISS = object()


class _Iter:
    """Переменная цикла — элемент выражения iter."""

    def __init__(self, node):
        self.iter = node


class _Ret:
    """Результат вызова функции этого файла: её return."""

    def __init__(self, name):
        self.name = name


class SelectError(Exception):
    """Карту не построить: вызывающий бежит на полный набор или предупреждает."""


class BaseUnavailable(SelectError):
    """Base нет в чекауте, и однократный fetch её не принёс: наблюдение — одна строка предупреждения."""


class NoHistory(SelectError):
    """Base на месте, но общего предка с HEAD нет: принести это нечем — одна строка предупреждения."""


@dataclass(frozen=True)
class Cand:
    """Литеральная часть пути-выражения.

    text — хвост пути от корня репозитория ("" — сам корень); base — "repo", если
    выражение растёт из __file__ или cwd, "outside" — путь вне карты (tmp_path), иначе
    "unknown" (сравнивается только хвост); dynamic — после литерала есть вычисляемая часть;
    joined — хвост приставлен оператором пути к неизвестному основанию (x / "data"):
    голое слово тогда компонент пути, а не просто текст.
    """
    text: str
    base: str = "unknown"
    dynamic: bool = False
    joined: bool = False


@dataclass
class _Func:
    name: str
    params: list  # [(параметр, позиция в позиционных аргументах или None)]
    defaults: dict  # параметр → выражение умолчания
    stars: list  # [(имя *args или **kwargs, только именованные)]
    supplied: bool  # тест, фикстура или хук: аргументы даёт pytest


@dataclass
class Selection:
    selected: list[str]
    reason: dict[str, list[str]]
    full: bool
    why_full: list[str] = field(default_factory=list)
    total: int = 0


def to_json(selection: Selection) -> dict:
    return asdict(selection)


class _Tree:
    """Файлы и каталоги репозитория; поиск по хвосту пути и по префиксу."""

    def __init__(self, paths):
        self.sorted = sorted(set(paths))
        self.files = frozenset(self.sorted)
        self.dirs = frozenset("/".join(parts[:i]) for path in self.sorted
                              for parts in [path.split("/")] for i in range(1, len(parts)))
        self.by_tail = defaultdict(list)
        self.dir_by_tail = defaultdict(list)
        self._under = {}
        for path in self.sorted:
            parts = path.split("/")
            for i in range(len(parts)):
                self.by_tail["/".join(parts[i:])].append(path)
        for folder in sorted(self.dirs):
            parts = folder.split("/")
            for j in range(len(parts)):
                self.dir_by_tail["/".join(parts[j:])].append(folder + "/")

    def resolve(self, text, exact=False):
        """Литерал пути → файлы и каталоги ("каталог/"); "" — корень ("/").
        Голое слово ("tools", "check") — путь только если выражение растёт из корня (exact)."""
        if text == "":
            return ["/"]
        if "/" not in text and "." not in text and not exact:
            return []
        return self.by_tail.get(text, []) + self.dir_by_tail.get(text, [])

    def under(self, prefix):
        """Известные файлы под префиксом; "/" — весь репозиторий."""
        if prefix not in self._under:
            self._under[prefix] = [f for f in self.sorted if prefix == "/" or f.startswith(prefix)]
        return self._under[prefix]


def _is_test(path):
    folder, _, name = path.rpartition("/")
    return folder in TEST_DIRS and name.startswith("test_") and name.endswith(".py")


def _is_conftest(path):
    return path == "conftest.py" or path.endswith("/conftest.py")


def _checked(path):
    """Код тестов: сами тесты, их помощники и conftest. Только здесь вычисляемый путь — неразрешённое.
    Модуль репозитория под тестом получает пути параметрами и окружением — их показывают тесты."""
    folder, _, name = path.rpartition("/")
    return name == "conftest.py" or folder in TEST_DIRS and name.endswith(".py")


def _interpreter(text: str) -> bool:
    """Литерал-имя интерпретатора в команде: python3, /usr/bin/python, sh, bash."""
    return bool(_PYTHON_EXE.fullmatch(text)) or text.rsplit("/", 1)[-1] in _SHELLS


def _is_python(root, path):
    if path.endswith(".py"):
        return True
    try:
        with open(root / path, "rb") as fh:
            return bool(_PY_SHEBANG.match(fh.read(160)))
    except OSError:
        return False


def _dotted_names(path):
    """Имена, под которыми файл импортируется, если на sys.path стоит любой его каталог."""
    *folders, name = path.split("/")
    stem = [] if name == "__init__.py" else [name[:-3] if name.endswith(".py") else name]
    names = []
    for i in range(len(folders) + 1):
        parts = folders[i:] + stem
        if parts and all(part.isidentifier() for part in parts):
            names.append(".".join(parts))
    return names


# --- git ----------------------------------------------------------------------------------------------------------


def _git(root: pathlib.Path, *args: str, none: type[SelectError] | None = None) -> bytes:
    """git …; rc 1 без единого байта в stdout и stderr — ответ «нет» (merge-base не нашёл общего предка),
    а не сбой: исключение none, когда оно задано."""
    try:
        proc = subprocess.run(["git", *args], cwd=root, env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"),
                              capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SelectError(f"git {' '.join(args)}: {exc}") from exc
    if proc.returncode:
        lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        if none is not None and proc.returncode == 1 and not proc.stdout.strip() and not lines:
            raise none(f"git {' '.join(args)}: нет общего предка")
        raise SelectError(f"git {' '.join(args)}: rc {proc.returncode}: {lines[-1] if lines else ''}")
    return proc.stdout


def tracked(root: pathlib.Path) -> list[str]:
    """Отслеживаемые файлы репозитория."""
    return [p for p in _git(root, "ls-files", "-z").decode("utf-8", "surrogateescape").split("\0") if p]


def changed_since(root: pathlib.Path, base: str) -> tuple[str, list[tuple[str, str]]]:
    """От merge-base(base, HEAD) до HEAD: (sha основания, [(статус git, путь)])."""
    sha = _git(root, "merge-base", base, "HEAD", none=NoHistory).decode("utf-8", "replace").strip()
    items = _git(root, "diff", "--name-status", "--no-renames", "-z", f"{sha}...HEAD") \
        .decode("utf-8", "surrogateescape").split("\0")
    return sha, [(items[i], items[i + 1]) for i in range(0, len(items) - 1, 2)]


# --- обход AST ----------------------------------------------------------------------------------------------------


def _dotted(node) -> str:
    """Последний компонент вызываемого (str, Path, resolve, walk, insert)."""
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _sys_path(fn) -> bool:
    """Вызов вида sys.path.insert(...): каталог задан как корень импортов, но не прочитан."""
    return isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Attribute) \
        and fn.value.attr == "path" and _dotted(fn.value.value) == "sys"


def _sets_directory(fn, last) -> bool:
    """sys.path.insert и chdir задают каталог, но не читают его."""
    return last in {"syspath_prepend", "chdir"} or (last in {"insert", "append", "extend"} and _sys_path(fn))


def _norm(text: str) -> tuple[str, bool] | None:
    """Литерал как путь: (хвост от корня репозитория, обходит ли каталог glob-ом); None — не путь."""
    if _is_prose(text):
        return None
    if text in ("", ".", "./", "/"):
        return "", False
    tail, glob = _cut_glob(re.sub(r"^(\./)+", "", text.split("::")[0]).rstrip("/"))
    return (tail, glob) if tail and not tail.startswith(("/", "~")) and "://" not in tail else None


def _cut_glob(tail: str) -> tuple[str, bool]:
    """"hooks/*.py" → каталог "hooks" и признак glob: каталог обходят."""
    glob = "*" in tail or "?" in tail
    if glob:
        tail = "/".join(part for part in tail.split("/") if "*" not in part and "?" not in part)
    return tail, glob


def _is_prose(text: str) -> bool:
    """Пробел, плейсхолдер, кавычка, доллар или обратный слэш — это текст, а не путь."""
    return any(ch.isspace() for ch in text) or bool(set(text) & _NOT_PATH)


def _path(left: str, right: str) -> str:
    return right if right.startswith("/") or not left else f"{left}/{right}"


def _up(cand: Cand, levels: int) -> Cand | None:
    """На levels уровней выше; выше корня репозитория пути нет."""
    parts = [p for p in cand.text.split("/") if p]
    if levels > len(parts):
        return None
    return Cand("/".join(parts[:len(parts) - levels]), cand.base, cand.dynamic, cand.joined)


def _shell_command(elts) -> bool | None:
    """Список — команда интерпретатора: True — оболочка (sh, bash), False — python, None — не интерпретатор.
    Начинается с -m/-c или содержит имя интерпретатора."""
    if elts and isinstance(elts[0], ast.Constant) and elts[0].value in ("-m", "-c"):
        return False
    for elt in elts:
        if _dotted(elt) == "executable":
            return False
        if not isinstance(elt, ast.Constant) or not isinstance(elt.value, str):
            continue
        if _PYTHON_EXE.fullmatch(elt.value):
            return False
        if elt.value.rsplit("/", 1)[-1] in _SHELLS:
            return True
    return None


def _compiled(arg):
    """exec(compile(текст, …), …) исполняет текст: смотрим на первый аргумент compile."""
    if isinstance(arg, ast.Call) and _dotted(arg.func) == "compile" and arg.args:
        return arg.args[0]
    return arg


def _fixture(stmt):
    """Функция с @pytest.fixture → (autouse, имя фикстуры); иначе None."""
    if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    for dec in stmt.decorator_list:
        kws = dec.keywords if isinstance(dec, ast.Call) else []
        if _dotted(dec.func if isinstance(dec, ast.Call) else dec) == "fixture":
            return _autouse(kws), _fixture_name(kws, stmt.name)
    return None


def _autouse(keywords) -> bool:
    """autouse с неизвестным значением считается включённым: отказ закрыт."""
    return any(kw.arg == "autouse" and getattr(kw.value, "value", True) is not False for kw in keywords)


def _fixture_name(keywords, default) -> str:
    alias = [kw.value.value for kw in keywords if kw.arg == "name" and isinstance(kw.value, ast.Constant)]
    return alias[0] if alias else default


def _requests_own(stmt, name) -> bool:
    """Переопределение обращается к перекрытому: просит своё же имя параметром (def inner(inner)) или литералом
    в request.getfixturevalue. Одно лишь имя в строке def — не просьба."""
    args = stmt.args
    if any(arg is not None and arg.arg == name for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs,
                                                           args.vararg, args.kwarg)):
        return True
    return any(isinstance(node, ast.Call) and _dotted(node.func) == "getfixturevalue" and node.args
               and isinstance(node.args[0], ast.Constant) and node.args[0].value == name for node in ast.walk(stmt))


def _split_conftest(body):
    """conftest.py → (что действует на все тесты каталога, [(имя, обычная фикстура)])."""
    shared, fixtures = [], []
    for stmt in body:
        mark = _fixture(stmt)
        if mark and not mark[0]:
            fixtures.append((mark[1], stmt))
        else:
            shared.append(stmt)
    return shared, fixtures


def _lines(source, stmts) -> str:
    """Исходник самих инструкций с декораторами — не всё между первой и последней: в нём ищут имена
    запрошенных фикстур, а между общими инструкциями conftest стоят обычные фикстуры."""
    lines, out = source.splitlines(), []
    for stmt in stmts:
        first = min([stmt.lineno] + [d.lineno for d in getattr(stmt, "decorator_list", ())])
        out.extend(lines[first - 1:stmt.end_lineno])
    return "\n".join(out)


def _is_const(stmt):
    """`NAME = "текст"` на модульном уровне."""
    return isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name) \
        and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)


def _single(values):
    """Единственное известное значение; значения разошлись или нет ни одного — None."""
    return next(iter(values)) if len(values) == 1 and None not in values else None


class _Builder:
    """Обходит AST python-файлов репозитория и копит рёбра карты."""

    def __init__(self, root, paths):
        self.root = root
        self.tree = _Tree(paths)
        self.py = [p for p in self.tree.under("/") if _is_python(root, p)]
        self.modules = defaultdict(list)
        for path in self.py:
            for name in _dotted_names(path):
                self.modules[name].append(path)
        self.edges = defaultdict(dict)  # откуда → {файл | "каталог/" | "/": вид зависимости}
        self.unknown = defaultdict(set)  # путь → что карта в нём не поняла
        self.scoped = {}  # "conftest.py::фикстура" → имя фикстуры (действует не на все тесты)
        self.own = set()  # фикстуры, просящие своё же имя: имя в их тексте — просьба об определении выше
        self.requesters = {}  # узел conftest → исходник: обычная фикстура и общая часть тоже просят фикстуры
        self.words = {}  # узел → слова его исходника: кого он просит фикстурами
        self.text = {}  # тест → исходник: ищем имена запрошенных фикстур
        self.consts = defaultdict(dict)  # файл → строковые константы модульного уровня
        self.here, self.env, self.cache, self.explained = "", {}, {}, set()
        self.checks, self.ready, self.dirty = False, False, set()  # ready: имена этого файла связаны
        self.module_env, self.file_imports, self.imported = {}, {}, {}  # константы-пути и импорты по файлам

    def build(self):
        trees = self._parse_all()
        self._constants(trees)
        for path, (tree, source) in trees.items():
            self._file(path, tree, source)
        by_conftest = defaultdict(list)  # conftest → [(узел, имя)] его обычных фикстур
        for node, name in self.scoped.items():
            by_conftest[node.split("::", 1)[0]].append((node, name))
        asks = defaultdict(lambda: defaultdict(set))  # кто просит → {тест: какие фикстуры в его цепочке}
        for test in (p for p in self.tree.under("/") if _is_test(p)):
            self.here = test
            chain = [c for c in self._conftests(test) if c in self.tree.files]  # ближайший → корень
            for conftest in chain:
                self.edge(conftest, "conftest")
            self._closure(by_conftest, chain, test, asks)
        self._link_fixtures(asks)
        return Graph(self.root, self.tree, self.edges, self.unknown, self.py)

    def _closure(self, by_conftest, chain, test, asks):
        """Именованные фикстуры, дошедшие бы до теста с цепочкой conftest chain. Имя встретилось словом в
        тексте запрашивающего (тест, другая фикстура, autouse-фикстура, pytestmark общей части) — берётся
        ближайшее к тесту определение, как ищет pytest; зависимости фикстуры — по той же цепочке от
        каталога теста, а не от её собственного conftest. Имя, запрошенное, пока исполняется одноимённая
        фикстура — ею самой (def inner(inner)) или той, что она попросила (helper(inner) внутри
        inner(helper)), — это определение на уровень выше неё: pytest считает одноимённые по стеку.
        Просьбы запоминаются по тесту; рёбрами их ставит _link_fixtures. Conftest, который карта не
        разобрала, просит только текстом общих инструкций — его нет; каждый тест каталога и так выбирается
        всегда из-за его неразрешённого."""
        defs = defaultdict(list)  # имя → определения по цепочке, ближайшее к тесту первым
        for conftest in chain:
            for node, name in by_conftest.get(conftest, ()):
                defs[name].append(node)
        queue = [(test, ())] + [(c, ()) for c in chain]  # (кто просит, какие одноимённые исполняются выше по пути)
        seen = set()
        while queue:
            source, active = queue.pop()
            if (source, active) in seen:
                continue
            seen.add((source, active))
            if source not in self.words:
                self.words[source] = set(re.findall(r"\w+", self.requesters.get(source) or self.text.get(source, "")))
            for name in sorted(self.words[source] & defs.keys()):
                deep = active.count(name)  # столько ближайших одноимённых заняты — берётся следующее
                if len(defs[name]) <= deep or (self.scoped.get(source) == name and source not in self.own):
                    continue  # цепочка исчерпана; имя в строке def своей фикстуры — не просьба о родителе
                node = defs[name][deep]
                queue.append((node, active + (name,)))
                asks[source][test].add(node)

    def _link_fixtures(self, asks):
        """Просьбы — рёбра. Зависимость, одна у всех тестов просящего (сам тест, фикстура или общая часть
        conftest), связывается с самим просящим — в объяснении видна цепочка; зависимость, которая у
        тестов различается (переопределена в conftest каталога), идёт напрямую от теста — чужой тест
        её не наследует."""
        for source, per_test in asks.items():
            common = set.intersection(*per_test.values())
            for test, nodes in per_test.items():
                self.here = source
                for node in nodes & common:
                    self.edge(node, "фикстура")
                self.here = test
                for node in nodes - common:
                    self.edge(node, "фикстура")

    @staticmethod
    def _conftests(test):
        """conftest.py каталога теста и всех каталогов выше, включая корень, — pytest грузит их до теста."""
        parts = test.split("/")
        return ["/".join(parts[:i]) + "/conftest.py" if i else "conftest.py" for i in range(len(parts) - 1, -1, -1)]

    def edge(self, target, kind):
        if target != self.here:
            self.edges[self.here][target] = kind

    def _parse_all(self):
        """Разбирает все python-файлы и собирает их строковые константы (CODE, NET_SCRIPT):
        аргумент python -c/-m и exec бывает задан константой этого или другого модуля."""
        trees = {}
        for path in self.py:
            try:
                source = (self.root / path).read_bytes().decode("utf-8")
                tree = ast.parse(source, filename=path)
            except (OSError, SyntaxError, ValueError) as exc:
                self.unknown[path].add(f"не разобран ({type(exc).__name__})")
                continue
            trees[path] = tree, source
            for stmt in tree.body:
                if _is_const(stmt):
                    self.consts[path].setdefault(stmt.targets[0].id, stmt.value.value)
        return trees

    @staticmethod
    def _imported_name(node, alias):
        """(модуль, уровень относительности, исходное имя): `import a.b.c as X` — a.b.c; `from a.b import c as X`
        — a.b.c либо атрибут a.b; `import a.b` без псевдонима связывает a."""
        if isinstance(node, ast.Import):
            return alias.name if alias.asname else alias.name.split(".")[0], 0, ""
        return node.module or "", getattr(node, "level", 0), alias.name.rsplit(".", 1)[-1]

    def _imports(self, tree):
        """Что импортировано в файле: связанное имя → (модуль, уровень, исходное имя)."""
        out = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    out[alias.asname or alias.name.split(".")[0]] = self._imported_name(node, alias)
        return out

    def _constants(self, trees):
        """Константы-пути уровня модуля (ROOT, REPO, DOCS): известны тем, что заданы здесь; mod.CONST из
        другого файла берётся отсюда — поэтому отдельный проход до обхода файлов."""
        for path, (tree, _) in trees.items():
            self.here, self.env = path, {"__file__": [Cand(path, "repo")]}
            self.imported = self.file_imports[path] = self._imports(tree)
            for stmt in tree.body:
                self._fresh()
                self._bind(stmt)
            self.module_env[path] = self.env
        self.checks, self.ready, self.dirty = False, False, set()

    def _file(self, path, tree, source):
        self.here, self.env, self.imported = path, dict(self.module_env[path]), self.file_imports[path]
        self.checks, self.ready, self.dirty = _checked(path), False, set()
        if self.checks:  # фикстуры pytest дают каталог вне карты
            self.env.update({name: [Cand("", _OUTSIDE)] for name in _TMP_FIXTURES})
        self._fresh()
        if self.checks:
            self._scopes(tree)
            self.ready = True
        if _is_test(path):
            self.text[path] = source
        conftest = _is_conftest(path)
        shared, fixtures = _split_conftest(tree.body) if conftest else (tree.body, [])
        self._scan(shared)
        if conftest:
            self.requesters[path] = _lines(source, shared)  # autouse-фикстуры, pytestmark, хуки
        for name, stmt in fixtures:  # обычная фикстура — свой узел: её импорты действуют не на все тесты
            self.here = f"{path}::{name}"
            self._fresh()
            self.scoped[self.here] = name
            self.requesters[self.here] = _lines(source, [stmt])
            if _requests_own(stmt, name):
                self.own.add(self.here)
            self._scan([stmt])

    def _fresh(self):
        """Кэш значений и уже объяснённые выражения живут один оператор."""
        self.cache, self.explained = {}, set()

    def _literal(self, node):
        """Строковая константа аргумента: литерал, константа этого файла или модуля (mod.CODE, pkg.mod.CODE)."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return self.consts[self.here.split("::")[0]].get(node.id)
        return self._imported_const(node) if isinstance(node, ast.Attribute) else None

    def _stems(self, name) -> list:
        """Каким модулем репозитория может быть имя: своим текстом либо тем, что импортировано под ним
        (`from a.b import c as X` — a.b.c, затем a.b; `import a.b.c as X` — a.b.c)."""
        module, level, origin = self.imported.get(name, (name, 0, ""))
        return [name] if level else [f"{module}.{origin}" if module and origin else origin or module, module]

    def _module_attr(self, node):
        """Атрибут модуля репозитория (mod.CODE, pkg.mod.CODE, под псевдонимом импорта):
        (файлы модуля, имя атрибута); None — база не модуль карты."""
        attrs, base = [], node
        while isinstance(base, ast.Attribute):
            attrs.append(base.attr)
            base = base.value
        if not isinstance(base, ast.Name):
            return None
        attrs.reverse()
        for stem in self._stems(base.id):
            for size in range(len(attrs)):
                files = self.modules.get(".".join([stem, *attrs[:size]]) if stem else "", ())
                if files:
                    return files, attrs[size]
            if not attrs and self.modules.get(stem or ""):
                return self.modules[stem], ""
        return None

    def _imported_const(self, node):
        """mod.CODE: строковая константа модульного уровня модуля репозитория, известного карте под этим
        именем или под псевдонимом импорта."""
        found = self._module_attr(node)
        if found is None or not found[1]:
            return None
        return _single({self.consts[p].get(found[1]) for p in found[0]})

    def _bind(self, stmt):
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            value = self._eval(stmt.value)
            if value is not None:  # каждая связь уровня модуля: X = "a"; X = "b" — оба пути
                self.env[stmt.targets[0].id] = list(dict.fromkeys(self.env.get(stmt.targets[0].id, []) + value))

    # --- имена внутри функций теста

    def _scopes(self, tree):
        """Кто чем связывает имя внутри функций: параметр, присваивание, переменная цикла, импорт.
        Значение непрозрачно, если в нём есть источник, которого карта не видит: окружение, argv,
        содержимое файла, вызов чужой функции, срез, f-строка, имя без связи. Непрозрачность
        распространяется до неподвижной точки (p = get(); q = p / "x"). Параметр помощника — аргументы
        его вызовов в этом файле; параметр теста, фикстуры и хука даёт pytest: фикстура этого файла —
        её return, tmp_path — вне карты, объект pytest — не путь; прочее (фикстура conftest или плагина,
        параметр хука) карте не видно."""
        self.binder, self.parent, self.classes, self.class_scopes = {}, {}, {}, set()
        self.binds, self.calls, self.funcs, self.rets = (defaultdict(lambda: defaultdict(list)),
                                                         defaultdict(list), {}, {})
        self.fixtures, self.autouse = defaultdict(list), set()
        self.func_names, self.rebound = set(), set()
        self.globals_of, self.nonlocals_of, self.nonlocal_binds, self.unpacks = {}, {}, [], []
        self.env_universal, self.ret_opaque, self.visiting = set(), set(), set()
        self._scope(tree.body, _MODULE)
        for fid, func in self.funcs.items():  # чем связаны параметры: аргументы вызовов, умолчание, фикстура
            sites = self.calls.get(func.name, ())
            for param, position in func.params:
                values = [site.args[position] for site in sites if position is not None and len(site.args) > position]
                values += [kw.value for site in sites for kw in site.keywords if kw.arg == param]
                if param in func.defaults:
                    values.append(func.defaults[param])
                if func.supplied:
                    if param in _TMP_FIXTURES and not values:
                        continue  # tmp_path и родня: их знает env — каталог вне карты
                    values += self._fixture_value(param)
                self.binds[fid][param].extend(values or [_OPAQUE])
            for star, keywords_only in func.stars:  # *args, **kwargs: всё, что подали позиционно и по имени
                given = [arg for site in sites for arg in site.args] if not keywords_only else []
                given += [kw.value for site in sites for kw in site.keywords]
                self.binds[fid][star].extend(given or [_OPAQUE])
        for scope, name, value in self.nonlocal_binds:  # объемлющая область известна после обхода файла
            self._enclosing(scope, name)[name].append(value)
        for target, value, scope in self.unpacks:  # что вернёт фикстура, известно после связывания параметров
            self._unpack(target, value, scope)
        self.dirty = set()
        while True:
            grown = False
            for scope, names in list(self.binds.items()):
                for name, values in names.items():
                    if (scope, name) not in self.dirty and any(
                            v is _OPAQUE or v is not _CLEAN and self._is_opaque(v) for v in values):
                        self.dirty.add((scope, name))
                        grown = True
            if not grown:
                return

    def _scope(self, body, scope):
        for stmt in body:
            for node in self._nodes(stmt):
                if isinstance(node, _FUNC):
                    self._function(node, scope)
                else:
                    self._link(node, scope)

    @staticmethod
    def _nodes(node):
        """Узел и его потомки в той же области: тела вложенных функций, лямбд и классов — другие области."""
        stack = [node]
        while stack:
            cur = stack.pop()
            yield cur
            if not isinstance(cur, (_FUNC, ast.ClassDef)):
                stack.extend(_kids(cur))

    def _function(self, node, scope):
        fid, args = id(node), node.args
        outer = self.parent[scope] if scope in self.class_scopes else scope  # из метода класс не виден
        self.parent[fid] = outer
        decorators = [d for d in getattr(node, "decorator_list", ())]
        name = getattr(node, "name", "")
        body = node.body if isinstance(node.body, list) else [node.body]
        own = [sub for stmt in body for sub in self._nodes(stmt)]
        self.globals_of[fid] = {n for sub in own if isinstance(sub, ast.Global) for n in sub.names}
        self.nonlocals_of[fid] = {n for sub in own if isinstance(sub, ast.Nonlocal) for n in sub.names}
        self.rets[fid] = [sub.value for sub in own if isinstance(sub, ast.Return) and sub.value is not None]
        fixture = [d for d in decorators if _dotted(d.func if isinstance(d, ast.Call) else d) == "fixture"]
        if any(isinstance(sub, (ast.Yield, ast.YieldFrom)) for sub in own) or any(
                _dotted(d.func if isinstance(d, ast.Call) else d) not in _KEEPS_RETURN for d in decorators):
            self.rets[fid].append(_OPAQUE)  # генератор или чужой декоратор: вернётся не return
        if name:
            self.func_names.add(name)
            self.binds[scope][name].append(_CLEAN)
            if fixture:  # фикстура этого файла: её return — значение параметра с её именем
                marks = [kw for d in fixture for kw in (d.keywords if isinstance(d, ast.Call) else [])]
                self.fixtures[_fixture_name(marks, name)].append(fid)
                if scope not in self.classes.values() and any(
                        isinstance(d, ast.Call) and _autouse(d.keywords) for d in fixture):
                    self.autouse.add(fid)
        positional = [*args.posonlyargs, *args.args]
        defaults = {a.arg: d for a, d in zip(positional[len(positional) - len(args.defaults):], args.defaults)}
        defaults.update({a.arg: d for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is not None})
        stars = [a for a in (args.vararg, args.kwarg) if a is not None]
        self.funcs[fid] = _Func(
            name, [(a.arg, i) for i, a in enumerate(positional) if not (i == 0 and a.arg in ("self", "cls"))]
            + [(a.arg, None) for a in args.kwonlyargs], defaults,
            [(a.arg, isinstance(a, ast.arg) and a is args.kwarg) for a in stars],
            bool(fixture) or name.startswith("pytest_") or _is_test(self.here) and name.startswith("test_"))
        for expr in (d for d in (*args.defaults, *args.kw_defaults, *decorators) if d is not None):
            for sub in self._nodes(expr):  # умолчания и декораторы считаются во внешней области
                if isinstance(sub, ast.Name):
                    self.binder.setdefault(id(sub), outer)
        self._scope(body, fid)
        for param in (*positional, *args.kwonlyargs, *stars):  # параметр без связи в теле — тоже имя своей области
            self.binder.setdefault(id(param), fid)

    def _link(self, node, scope):
        """Узел своей области: где живёт имя и чем оно связано."""
        if isinstance(node, ast.Name):
            self.binder[id(node)] = scope
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                self._assign(target, node.value, scope)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            self._assign(node.target, node.value, scope)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            left = ast.Name(id=node.target.id, ctx=ast.Load())
            self.binder[id(left)] = scope
            self._assign(node.target, ast.BinOp(left=left, op=node.op, right=node.value), scope)
        elif isinstance(node, ast.NamedExpr):
            self._assign(node.target, node.value, scope)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            self._assign(node.target, _Iter(node.iter), scope)
        elif isinstance(node, ast.ClassDef):
            self.classes[node.name] = id(node)  # тело класса — своя область: C.CFG ищут в ней
            self.class_scopes.add(id(node))
            self.parent[id(node)] = scope  # из методов класс не виден: видно то, что объемлет класс
            self.binds[scope][node.name].append(_CLEAN)
            self._scope(node.body, id(node))
            for expr in (*node.decorator_list, *node.bases, *node.keywords):
                for sub in self._nodes(expr.value if isinstance(expr, ast.keyword) else expr):
                    if isinstance(sub, ast.Name):
                        self.binder.setdefault(id(sub), scope)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:  # откуда имя: модуль репозитория или установленный пакет
                self.binds[scope][alias.asname or alias.name.split(".")[0]].append(_CLEAN)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    self._assign(item.optional_vars, item.context_expr, scope)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, (ast.Name, ast.Attribute)):
                self.calls[_dotted(node.func)].append(node)
            self._env_bind(node, scope)

    def _assign(self, target, value, scope):
        if isinstance(value, _Iter) and isinstance(value.iter, (ast.Tuple, ast.List)):
            for element in value.iter.elts:  # переменная цикла — любой из элементов литерала
                self._assign(target, element, scope)
        elif isinstance(target, ast.Name):
            if target.id in self.globals_of.get(scope, ()):
                scope = _MODULE  # global X: имя уровня модуля
            elif target.id in self.nonlocals_of.get(scope, ()):
                self.nonlocal_binds.append((scope, target.id, value))
                return
            if target.id in self.func_names or target.id in self.classes:
                self.rebound.add(target.id)  # имя функции или класса перехвачено: её return больше не аргумент
            self.binds[scope][target.id].extend(
                value.elts if isinstance(value, (ast.Tuple, ast.List)) else [value])
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element, pair in self._pairs(target, value, scope):
                self._assign(element, pair, scope)
        elif isinstance(target, ast.Starred):
            self._assign(target.value, _OPAQUE, scope)
        elif _str_key(target):
            self._env_set(_str_key(target), value, scope)
        elif key := _chain(target):
            self.binds[_MODULE][key].append(value)  # self.cfg = …: по имени, для всего файла

    def _pairs(self, target, value, scope):
        """(элемент распаковки, его значение): литерал — поэлементно, как и единственный return функции
        этого файла и выражение-генератор (a, b = tmp / n for n in ("a", "b")); имя — когда связаны
        параметры (фикстура возвращает кортеж); иначе неизвестно, какой элемент где."""
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and self._local(value.func.id) \
                and len(self._returns(value.func.id)) == 1:
            value = self._returns(value.func.id)[0]
        if isinstance(value, ast.Name):
            self.unpacks.append((target, value, scope))
            return []
        if isinstance(value, (ast.GeneratorExp, ast.ListComp)) and len(value.generators) == 1:
            return [(element, value.elt) for element in target.elts]
        if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts):
            return list(zip(target.elts, value.elts))
        return [(element, _OPAQUE) for element in target.elts]

    def _unpack(self, target, value, scope):
        """a, b = name: имя связано только кортежами той же длины — поэлементно; иначе неизвестно."""
        values = self.binds[self._binding_scope(value)].get(value.id, [])
        tuples = [v for v in values if isinstance(v, (ast.Tuple, ast.List))]
        if values and len(tuples) == len(values) and all(len(t.elts) == len(target.elts) for t in tuples):
            for tup in tuples:
                for element, pair in zip(target.elts, tup.elts):
                    self._assign(element, pair, scope)
        else:
            for element in target.elts:
                self._assign(element, _OPAQUE, scope)

    def _enclosing(self, scope, name):
        """Таблица имён ближайшей объемлющей области, где name связано (nonlocal)."""
        scope = self.parent[scope]
        while scope != _MODULE and name not in self.binds[scope]:
            scope = self.parent[scope]
        return self.binds[scope]

    def _binding_scope(self, node):
        """Область, где связано имя (из своей и объемлющих); _MODULE — нигде."""
        scope = self.binder.get(id(node), _MODULE)
        while scope != _MODULE and node.id not in self.binds[scope]:
            scope = self.parent[scope]
        return scope

    def _env_bind(self, node, scope):
        """Переменную окружения задали вызовом: os.environ.update(…), monkeypatch.setenv, os.putenv."""
        last, args = _dotted(node.func), node.args
        if last in {"setenv", "putenv"} and len(args) > 1 and isinstance(args[0], ast.Constant) \
                and isinstance(args[0].value, str):
            self._env_set(f"os.environ[{args[0].value!r}]", args[1], scope)
        elif last == "setitem" and len(args) > 2 and _chain(args[0]) == "os.environ" \
                and isinstance(args[1], ast.Constant) and isinstance(args[1].value, str):
            self._env_set(f"os.environ[{args[1].value!r}]", args[2], scope)
        elif last == "update" and args and isinstance(node.func, ast.Attribute) \
                and _chain(node.func.value) == "os.environ" and isinstance(args[0], ast.Dict):
            for key, value in zip(args[0].keys, args[0].values):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    self._env_set(f"os.environ[{key.value!r}]", value, scope)

    def _env_set(self, key, value, scope):
        """Значение ключа чистое, если оно задано всем тестам файла: на уровне модуля, в autouse-фикстуре
        или хуке. В помощнике или обычной фикстуре его мог не быть до чтения — тогда читается извне."""
        self.binds[_MODULE][key].append(value)
        func = self.funcs.get(scope)
        if scope == _MODULE or scope in self.autouse or func is not None and func.name.startswith("pytest_"):
            self.env_universal.add(key)

    def _is_opaque(self, node) -> bool:
        """В выражении есть источник, которого карта не видит."""
        stack = [node]
        while stack:
            node = stack.pop()
            if node is _CLEAN:
                continue
            if node is _OPAQUE:
                return True
            if isinstance(node, ast.Constant):
                continue
            if isinstance(node, ast.Name):
                if self._unknown_name(node):
                    return True
            elif isinstance(node, _Ret):
                if self._returns_opaque(node.name):
                    return True
            elif isinstance(node, _Iter):
                stack.append(node.iter)
            elif isinstance(node, ast.Attribute):
                cands = self._eval(node)
                key = _chain(node)
                if cands is not None and self._placed(cands):
                    continue  # mod.__file__, x.parent, request.path: путь с известным основанием
                if node.attr in _PATH_ATTRS:  # x.parent, x.name: путь или его кусок — как сам x
                    stack.append(node.value)
                elif key is not None and key in self.binds[_MODULE]:  # self.cfg = …
                    if (_MODULE, key) in self.dirty:
                        return True
                elif (values := self._class_values(node)) is not None:  # C.CFG: класс этого файла
                    if not values:
                        return True  # нет в теле класса: унаследован или задан динамически
                    stack.extend(values)
                elif not self._library_value(node):
                    return True  # os.environ, sys.argv, sys.path, request.param, атрибут чужого объекта
            elif isinstance(node, ast.Subscript):
                key = _str_key(node)
                if key is not None and key in self.binds[_MODULE]:  # env["K"] = …, os.environ["K"] = …
                    if key not in self.env_universal or (_MODULE, key) in self.dirty:
                        return True  # задано не всем тестам файла — откуда значение, не видно
                else:
                    stack.extend((node.value, node.slice))
            elif isinstance(node, ast.Call):
                parts = self._call_parts(node)
                if parts is None:
                    return True
                stack.extend(parts)
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and self._rooted(node.left):
                continue  # известное основание: путь в корне репозитория или вне карты, каким бы ни был хвост
            elif isinstance(node, (ast.JoinedStr, ast.Await, ast.Yield, ast.YieldFrom, *_FUNC)):
                return True  # путь, собранный форматированием; функция или корутина как значение
            else:
                stack.extend(_kids(node))
        return False

    def _unknown_name(self, node) -> bool:
        """Имя не связано в своей области (и в объемлющих) — или связано непрозрачным значением."""
        scope = self._binding_scope(node)
        if node.id in self.binds[scope]:
            return (scope, node.id) in self.dirty
        cands = self.env.get(node.id)
        return cands is None or not self._placed(cands)

    def _class_values(self, node):
        """C.ATTR — значения ATTR в теле класса C этого файла; None — база не такой класс."""
        base = node.value
        if not isinstance(base, ast.Name) or base.id not in self.classes or base.id in self.rebound \
                or base.id in self.imported or self._binding_scope(base) != _MODULE:
            return None
        return self.binds[self.classes[base.id]].get(node.attr, [])

    def _library_value(self, node) -> bool:
        """Атрибут — не источник: строковая константа модуля репозитория (mod.CODE) или атрибут
        установленного пакета (os.sep), кроме внешних источников (os.environ, sys.argv, sys.path)."""
        if self._imported_const(node) is not None:
            return True
        module, level, _ = self.imported.get(getattr(node.value, "id", None), ("", 0, ""))
        return module != "" and not self._from_repo(module, level) and node.attr not in _SOURCE_ATTRS \
            and _chain(node) != "sys.path"

    def _from_repo(self, module, level) -> bool:
        """Модуль импорта — модуль репозитория, а не установленный пакет."""
        parts = module.split(".")
        return level > 0 or any(".".join(parts[:i]) in self.modules or "/".join(parts[:i]) in self.tree.dirs
                                for i in range(1, len(parts) + 1))

    def _returns(self, name) -> list:
        """Что возвращают функции этого файла с этим именем."""
        return [ret for fid, func in self.funcs.items() if func.name == name for ret in self.rets[fid]]

    def _returns_opaque(self, name) -> bool:
        if name in self.visiting:
            return True  # рекурсия: конец цепочки не виден
        if name in self.ret_opaque:
            return True
        self.visiting.add(name)
        try:
            if any(self._is_opaque(ret) for ret in self._returns(name)):
                self.ret_opaque.add(name)  # непрозрачным return остаётся: помнить можно только его
                return True
            return False
        finally:
            self.visiting.discard(name)

    def _local(self, name) -> bool:
        """Функция определена в этом файле, и её имя не перехвачено импортом или присваиванием."""
        return name in self.func_names and name not in self.imported and name not in self.rebound

    def _outside_module(self, name) -> bool:
        """Имя — импорт модуля временных каталогов (tempfile): его результат вне карты."""
        return name not in self.rebound and self.imported.get(name, ("", 0, ""))[0] in _OUTSIDE_MODULES

    def _fixture_value(self, param) -> list:
        """Чем pytest связывает параметр теста, фикстуры или хука: фикстура этого файла — её return;
        объект pytest (monkeypatch, request) — не путь; прочее (фикстура conftest или плагина,
        параметр хука) — непрозрачно: значение карте не видно."""
        if param in self.fixtures:
            return [ret for fid in self.fixtures[param] for ret in self.rets[fid]]
        return [] if param in _PYTEST_OBJECTS else [_OPAQUE]

    def _call_parts(self, node):
        """Что проверить у вызова, результат которого может быть путём: у функции пути (str, Path, join,
        iterdir) — получатель и аргументы; у функции этого файла — её return и аргументы; у методов
        tmp_path и tempfile — аргументы (результат вне карты). None — чужой вызов: результат карте не виден."""
        fn, last = node.func, _dotted(node.func)
        owner = fn.value if isinstance(fn, ast.Attribute) else None
        keywords = [kw.value for kw in node.keywords if kw.arg not in _NOT_PATH_KW]
        if last in _PATH_API:
            return ([owner] if owner is not None else []) + list(node.args) + keywords
        if isinstance(owner, ast.Name) and (owner.id in _TMP_FIXTURES and owner.id not in self.rebound
                                            or self._outside_module(owner.id)):
            return list(node.args) + keywords
        if last == "home" and isinstance(owner, ast.Name) and owner.id in _CONSTRUCT:
            return []
        name = fn.id if isinstance(fn, ast.Name) else last
        return [_Ret(name), *node.args] if self._local(name) else None

    def _rooted(self, node) -> bool:
        """Левая часть — известное основание пути: имя уровня модуля (ROOT из __file__), не перехваченное
        локальной связью, или выражение от такого имени."""
        while True:
            if isinstance(node, ast.Name):
                scope = self._binding_scope(node)
                if scope != _MODULE and node.id in self.binds[scope]:
                    return False  # локальная переменная с тем же именем
                cands = self.env.get(node.id)
                return cands is not None and any(c.base != "unknown" for c in cands) \
                    and (_MODULE, node.id) not in self.dirty
            if not isinstance(node, (ast.Attribute, ast.Call, ast.BinOp)):
                return False
            node = node.value if isinstance(node, ast.Attribute) else node.left if isinstance(node, ast.BinOp) \
                else node.args[0] if node.args else node.func

    # --- импорты

    def _import(self, node):
        if isinstance(node, ast.Import):
            for alias in node.names:
                self._absolute(alias.name, ())
        elif node.level:
            self._flag(self._relative(node))
        else:
            self._absolute(node.module, [alias.name for alias in node.names])

    def _flag(self, names):
        """Импорты, которые карта не разрешает, — неразрешённое этого файла."""
        if names:
            self.unknown[self.here].add("импорт не разрешён: " + ", ".join(names))

    def _absolute(self, module, names=()):
        """Ребро к каждому префиксу и имени, нашедшимся в репозитории.
        Индекс знает любое имя любого python-файла при любом корне импорта, поэтому
        литеральный импорт мимо индекса ведёт вне репозитория и от его файлов не
        зависит — неразрешённым он не считается. Каталог без __init__.py (orchestration/,
        tools/) сам не модуль: смотрим все префиксы, а `import tools.hh` без модуля —
        зависимость от всего каталога пакета имён."""
        parts = module.split(".")
        full = [".".join(parts[:size]) for size in range(1, len(parts) + 1)] + [f"{module}.{n}" for n in names]
        for name in full:
            for path in self.modules.get(name, ()):
                self.edge(path, "импортирует")
        if not names and not self.modules.get(module) and module.replace(".", "/") in self.tree.dirs:
            self.edge(module.replace(".", "/") + "/", "импортирует")

    def _relative(self, node):
        """from .x import y — от каталога файла; выше корня репозитория — не разрешить."""
        shown = "." * node.level + (node.module or "")
        folders = self.here.split("/")[:-1]
        if node.level > len(folders) + 1:
            return [shown]
        found, submodules = self._relatives(node, folders)
        for path in found + submodules:
            self.edge(path, "импортирует")
        return [shown] if not found and (node.module or not submodules) else []

    def _relatives(self, node, folders):
        """Сам модуль из `from .x` и подмодули из `import a, b` — относительно каталога файла."""
        anchor = folders[:len(folders) - node.level + 1]
        target = anchor + node.module.split(".") if node.module else anchor
        return self._module_files(target), [p for a in node.names for p in self._module_files(target + [a.name])]

    def _module_files(self, parts):
        base = "/".join(parts)
        return [p for p in (base + ".py", base + "/__init__.py") if p in self.tree.files]

    def _code_call(self, node, depth):
        """import_module/__import__/find_spec/run_module: со строковой константой — импорт, с вычисляемым — неразрешённое.
        run_path/spec_from_file_location/…Loader: модуль из файла; путь вычисляется — неразрешённое.
        exec/eval: со строковой константой — код строкой (импорты внутри считаются), с вычисляемым — неразрешённое.
        compile(...) только компилирует текст и ничего не импортирует — не учитывается;
        obj.exec(...) — метод чужого объекта, к встроенному exec отношения не имеет."""
        last, builtin = _dotted(node.func), isinstance(node.func, ast.Name) and node.func.id
        if last in _FILE_LOADERS:
            if len(node.args) > _FILE_LOADERS[last]:
                self._need_path(node.args[_FILE_LOADERS[last]], last, node,
                                f"динамический импорт: {last}(<вычисляемый путь>)")
            return
        text = self._literal(_compiled(node.args[0]) if node.args else None)
        if last in _DYNAMIC:
            self._dynamic(last, text)
        elif builtin == _EXEC:
            self._exec(text, depth)
        elif builtin == _EVAL and text is None:
            self.unknown[self.here].add("исполняется вычисляемый код: eval(...)")

    def _fixture_call(self, node):
        """request.getfixturevalue(имя): имя вычисляется — какая фикстура исполнится, карте не видно."""
        if _dotted(node.func) == "getfixturevalue" and self.ready \
                and (not node.args or not isinstance(node.args[0], ast.Constant)):
            self.unknown[self.here].add("фикстура запрошена по вычисляемому имени")

    def _dynamic(self, last, text):
        if text is None:
            self.unknown[self.here].add(f"динамический импорт: {last}(<вычисляемое имя>)")
        else:
            self._absolute(text)

    def _exec(self, text, depth):
        if text is None:
            self.unknown[self.here].add("исполняется вычисляемый код: exec(...)")
        else:
            self._code(text, depth)

    def _argv(self, node, depth):
        """Команда интерпретатора (python, sh) в списке аргументов: -m модуль — импорт, -c "код" — код
        строкой, скрипт — файл. Модуль, код или путь к скрипту вычисляются — неразрешённое.
        `git commit -m x` и `setfacl -m …` — не интерпретатор: список обязан быть его командой."""
        shell = _shell_command(node.elts)
        if shell is None:
            return
        for flag, arg in zip(node.elts, node.elts[1:]):
            self._switch(flag, arg, depth, shell)
        self._script(node.elts)

    def _switch(self, flag, arg, depth, shell):
        if not isinstance(flag, ast.Constant) or not isinstance(flag.value, str):
            return
        if isinstance(arg, ast.Constant) and not isinstance(arg.value, str):
            return  # не строка — за флагом не код и не имя модуля: это не команда интерпретатора
        text = self._literal(arg)
        if _CODE_FLAG.fullmatch(flag.value):
            if text is not None:
                self._code(text, depth)
            elif self._unseen(arg) if shell else True:
                # код python разбирается только с литерала: он может импортировать что угодно; код
                # оболочки не разбирается и с литерала — неразрешённое, только если в нём невидимый источник
                self.unknown[self.here].add("исполняется вычисляемый код: -c(<вычисляемое>)")
        elif not shell and flag.value == "-m":
            self._dynamic("-m", text)

    def _script(self, elts):
        """python|sh [опции] скрипт: первый после интерпретатора элемент не-опция — скрипт (после него —
        аргументы скрипта). Путь к скрипту вычисляется — какой файл исполнится, карте не видно; -m/-c выше."""
        value = False
        for elt in elts:
            if value:
                value = False
            elif _dotted(elt) == "executable" or (isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                                                   and _interpreter(elt.value)):
                continue
            elif not isinstance(elt, ast.Constant):
                self._need_path(elt, "скрипт интерпретатора")
                return
            elif not isinstance(elt.value, str) or not elt.value.startswith("-") \
                    or _CODE_FLAG.fullmatch(elt.value) or elt.value == "-m":
                return
            else:
                value = elt.value in _SCRIPT_OPTS

    def _code(self, text, depth):
        """Код строкой разбирается как код этого же файла; текст — не python, и это нормально
        (команда бывает оболочечной). Глубже трёх вложений — неразрешённое, а не тишина."""
        if depth >= 3:
            self.unknown[self.here].add("код вложен глубже трёх строк: карту не построить")
            return
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return
        self._scan(tree.body, depth + 1)

    # --- пути

    def _eval(self, node):
        """Путь-выражение → литеральные части; None — выражение не про путь."""
        hit = self.cache.get(id(node), _MISS)
        if hit is _MISS:
            hit = self.cache[id(node)] = self._value(node)
        return hit

    def _value(self, node):
        handler = _VALUE.get(type(node))  # остальные типы узлов — не пути
        return handler(self, node) if handler else None

    def _constant(self, node):
        return [Cand(node.value)] if isinstance(node.value, str) else None

    def _name(self, node):
        if (_MODULE, node.id) in self.dirty:  # global X: X = os.environ[…] — литерал первой связи не в счёт
            return None
        return self.env.get(node.id)

    def _attribute(self, node):
        if _chain(node) == "request.path":  # pytest: файл теста
            return [Cand(self.here.split("::")[0], "repo")]
        found = self._module_attr(node)
        if node.attr == "__file__" and found:  # у импортированного модуля — файл этого модуля
            return [Cand(f, "repo") for f in found[0]]
        if found and found[1] and node.attr != "parent":  # mod.CONST: константа-путь уровня модуля репозитория
            return [c for f in found[0] for c in self.module_env.get(f, {}).get(found[1], ())] or None
        if node.attr == "parent":
            return self._shift(node.value, 1, "parent", node)
        return None

    def _subscript(self, node):
        index = node.slice.value if isinstance(node.slice, ast.Constant) else None
        if isinstance(node.value, ast.Attribute) and node.value.attr == "parents" \
                and isinstance(index, int) and index >= 0:
            return self._shift(node.value.value, index + 1, "parents", node)
        return None

    def _shift(self, operand, levels, what, owner):
        """operand на levels уровней выше; выше корня репозитория пути нет."""
        base = self._eval(operand)
        if not base:
            self._need_path(operand, what, owner)
            return None
        out = [_up(cand, levels) for cand in base]
        return out if out and all(out) else None

    def _join(self, node):
        left, right = self._eval(node.left), self._eval(node.right)
        if isinstance(node.op, ast.Div):
            return self._div(node, left, right)
        if isinstance(node.op, ast.Add) and left and right:
            if any(c.dynamic for c in left):  # за вычисляемой частью суффикс — не хвост: остаётся известный префикс
                return left
            return [Cand(c.text + r.text, c.base, r.dynamic, r.joined) for c in left for r in right]  # str(ROOT / "a") + "/b.py"
        if isinstance(node.op, ast.Add) and left and not isinstance(node.right, ast.Constant):
            return [Cand(c.text, c.base, True, c.joined) for c in left]  # str(ROOT / "data") + name
        return None

    def _div(self, node, left, right):
        """a / b: литеральные части собираются; после вычисляемой части начинается dynamic.
        Число — не путь. Хвост-литерал при вычисляемом основании (x / "data") узнаёт каталог по имени."""
        if any(isinstance(side, ast.Constant) and not isinstance(side.value, str) for side in (node.left, node.right)):
            return None
        joined = left is None
        left = left or [Cand("")]
        if right is None:
            return [Cand(c.text, c.base, True, c.joined) for c in left]
        return [Cand(_path(c.text, r.text), c.base, c.dynamic or r.dynamic, joined or r.joined)
                for c in left for r in right]

    def _call(self, node):
        fn, last = node.func, _dotted(node.func)
        owner = fn.value if isinstance(fn, ast.Attribute) else None
        self._check_use(node, fn, last, owner)
        if last in _PASS:  # str(x), Path(x), pathlib.Path(x), x.resolve(), os.path.abspath(x)
            path_api = isinstance(owner, ast.Attribute) and owner.attr == "path" and bool(node.args)
            target = node.args[0] if path_api or last in _CONSTRUCT and node.args \
                else owner if owner is not None else next(iter(node.args), None)
            return self._eval(target)
        if last in {"join", "joinpath"}:
            return self._fold(([fn.value] if last == "joinpath" and isinstance(fn, ast.Attribute) else [])
                              + node.args)
        if last == "dirname" and node.args:
            return self._shift(node.args[0], 1, "dirname", node)
        return [Cand("", "repo")] if last in {"cwd", "getcwd"} else None  # каталог запуска — корень репозитория

    def _check_use(self, node, fn, last, owner):
        """Операнд вызова здесь заведомо путь (конструктор — аргумент, метод — получатель, функция — первый
        аргумент; без позиционных — именованные): в нём нет литерала и значение не поданное — неразрешённое
        этого файла."""
        root = owner.id if isinstance(owner, ast.Name) else None  # os, shutil, io
        first = node.args[:1] + [kw.value for kw in node.keywords if kw.arg not in _NOT_PATH_KW]
        flagged = False
        if last in _CONSTRUCT:
            flagged = any(self._need_path(arg, last) for arg in first)
        elif owner is not None and last in _PATH_METHODS:
            flagged = self._need_path(owner, last)
        if (last == "open" and (isinstance(fn, ast.Name) or root == "io")
                or root == "os" and last in _OS_FILES or root in _FILE_MODULES
                or isinstance(owner, ast.Attribute) and owner.attr == "path" and last != "join"):
            flagged = any(self._need_path(arg, last) for arg in first) or flagged
        elif root == "tempfile":
            flagged = any(self._need_path(kw.value, "dir") for kw in node.keywords if kw.arg == "dir")
        if flagged:
            self.explained.add(id(node))

    def _placed(self, cands) -> bool:
        """Хватит ли кандидату того, что о нём известно. Без вычисляемой части — известного основания или
        литерала. С вычисляемой частью основание не выручает: Path.cwd() / переменная может назвать что
        угодно, поэтому литеральная часть обязана назвать карте файл или каталог (тем же поиском, что при
        чтении). Обрывок имени — fixtures/case_ + переменная — не называет ничего: читать по нему нечего,
        и молча пропустить его нельзя."""
        return any(not c.dynamic and (c.base != "unknown" or c.text) or c.text and self._names(c) for c in cands)

    def _names(self, cand) -> bool:
        """Литеральная часть кандидата называет карте хоть один файл или каталог."""
        norm = _norm(cand.text)
        return norm is not None and bool(self._hits(cand, norm))

    def _unseen(self, node) -> bool:
        """В выражении есть невидимый карте источник (и имена файла уже связаны). Код оболочки, собранный
        форматированием, виден настолько, насколько видны его подстановки: сам он всё равно не разбирается."""
        if not self.ready:
            return False
        if isinstance(node, ast.JoinedStr):
            return any(self._is_opaque(part.value) for part in node.values if isinstance(part, ast.FormattedValue))
        return self._is_opaque(node)

    def _blind(self, node) -> bool:
        """Операнд может быть путём, но литерала в нём карте не видно."""
        if isinstance(node, ast.Constant):
            return False
        cands = self._eval(node)
        return cands is None or not self._placed(cands)

    def _need_path(self, node, what, owner=None, note=None) -> bool:
        """node здесь обязан быть путём (Path(x), x.read_text(), open(x), модуль из файла). Он слеп, и значение
        его не поданное (параметр, переменная из tmp_path) — неразрешённое этого файла.
        owner — выражение, объяснённое этой проверкой: внешняя проверка его не повторяет."""
        if not self.ready or isinstance(node, ast.Constant) or id(node) in self.explained \
                or not self._blind(node):
            return False  # до связывания имён файла (константы модуля) флагов не ставит: их ставит обход
        if not self._is_opaque(node):
            return False
        if id(node) in self.explained:  # внутри уже сработала проверка вложенного вызова — она и объясняет
            return False
        self.unknown[self.here].add(note or f"вычисляемый путь: {what}(...)")
        self.explained.add(id(owner if owner is not None else node))
        return True

    def _fold(self, args):
        """Части пути складываются слева направо; основание — у первой известной части;
        за вычисляемой частью литералы — только хвост."""
        out = None
        for arg in args:
            part = self._eval(arg)
            if part is None:  # вычисляемая часть
                out = [Cand(c.text, c.base, True, True) for c in out] if out is not None \
                    else [Cand("", "unknown", True, True)]
            elif out is None:
                out = part
            else:
                out = [Cand(_path(c.text, r.text), c.base, c.dynamic or r.dynamic,
                            True if c.dynamic else c.joined or r.joined) for c in out for r in part]
        return out if out is not None else [Cand("")]

    def _emit(self, cands, iterate, argument):
        for cand in cands:
            norm = _norm(cand.text)
            if norm is not None:
                self._emit_hits(cand, norm, iterate, argument)

    def _hits(self, cand, norm):
        """Что называет литеральная часть кандидата. Основание неизвестно, а хвост собрали оператором пути
        или за вычисляемой частью — голое слово в хвосте компонент пути: ищем и по имени (x / "data",
        join(x, "data", name))."""
        exact = cand.base == "repo" or cand.base == "unknown" and (cand.dynamic or cand.joined)
        return self.tree.resolve(norm[0], exact)

    def _emit_hits(self, cand, norm, iterate, argument):
        for hit in self._hits(cand, norm):
            if not hit.endswith("/"):
                self.edge(hit, "читает")
            elif _reads_dir(cand, norm, iterate, argument, hit == "/"):
                self.edge(hit, "читает весь репозиторий" if hit == "/" else "читает каталог")

    def _children(self, node, iterate):
        """Дети узла с их контекстом: обход каталога, передача каталога аргументом, пропуск."""
        if not isinstance(node, ast.Call):
            return [(child, False, False, False) for child in _kids(node)]
        fn, last = node.func, _dotted(node.func)
        # текстовая операция (f.startswith("tools/"), print, format): каталог — строка, не чтение
        passed = last not in _TEXT_CALLS
        no_read = _sets_directory(fn, last)
        over = last in _ITERATE
        out = [] if not isinstance(fn, ast.Attribute) else [(fn.value, over, passed, False)]
        out += [(kw.value, False, passed, no_read or kw.arg == "cwd") for kw in node.keywords]
        out += [(arg, over and i == 0, passed, no_read) for i, arg in enumerate(node.args)]
        return out

    def _scan(self, body, depth=0):
        """Стек узлов с контекстом от родителя: (обходит каталог, передан аргументом, пропуск)."""
        stack = [(stmt, False, False, False) for stmt in body]
        while stack:
            node, iterate, argument, skip = stack.pop()
            if skip:  # аргумент sys.path.insert, chdir, cwd: путь задан, но не читается
                stack.extend((child, False, False, True) for child in _kids(node))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                self._import(node)
            else:
                if isinstance(node, ast.Call):
                    self._code_call(node, depth)
                    self._fixture_call(node)
                if isinstance(node, (ast.List, ast.Tuple)):
                    self._argv(node, depth)
                cands = self._eval(node)
                if cands is not None:
                    self._emit(cands, iterate, argument)
                else:
                    stack.extend(self._children(node, iterate))


_NO_PATH_FIELDS = frozenset({"ctx", "op", "ops", "is_async", "type_comment", "conversion", "kind"})


def _reads_dir(cand, norm, iterate, argument, whole) -> bool:
    """Каталог читается, если его обходят (glob/walk), передают целиком или достраивают к нему путь.
    Корень репозитория сам по себе — не чтение: только обход или достройка, и только из корня."""
    if whole:
        return cand.base == "repo" and (cand.dynamic or norm[1] or iterate)
    return cand.dynamic or norm[1] or iterate or argument


def _chain(node) -> str | None:
    """self.cfg, obj.a.b — цепочка имён текстом; иначе None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return f"{node.id}.{'.'.join(reversed(parts))}" if parts and isinstance(node, ast.Name) else None


def _str_key(node) -> str | None:
    """Срез по строке-литералу (env["K"], os.environ["K"]) текстом — ключ, по которому связывают значение."""
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
        return ast.unparse(node)
    return None


def _kids(node):
    """Дети AST без контекстов (Load/Store) и операторов: в них ни путей, ни импортов не бывает."""
    for name in node._fields:
        if name not in _NO_PATH_FIELDS:
            value = getattr(node, name, None)
            if isinstance(value, ast.AST):
                yield value
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, ast.AST):
                        yield item


_VALUE = {ast.Constant: _Builder._constant, ast.Name: _Builder._name, ast.Attribute: _Builder._attribute,
          ast.Subscript: _Builder._subscript, ast.BinOp: _Builder._join, ast.Call: _Builder._call}


# --- карта и выбор -----------------------------------------------------------------------------------------------


class Graph:
    """Карта репозитория: тесты, рёбра зависимостей и обратный индекс."""

    def __init__(self, root, tree, edges, unknown, py):
        self.root, self.tree, self.edges = root, tree, edges
        self.unknown = {p: sorted(v) for p, v in unknown.items()}
        self.tests = [p for p in tree.under("/") if _is_test(p)]
        self.py = frozenset(py)
        self.dir_users = []  # (префикс, кто читает каталог)
        self.rev = defaultdict(set)  # файл → кто от него зависит
        for src, deps in edges.items():
            for dst in deps:
                if dst.endswith("/"):
                    self.dir_users.append((dst, src))
                for path in tree.under(dst) if dst.endswith("/") else [dst]:
                    self.rev[path].add(src)
        self._uncertain = None

    @classmethod
    def build(cls, root: pathlib.Path, paths) -> "Graph":
        """paths — файлы карты (tracked(root) плюс новые файлы с диска)."""
        was = gc.isenabled()
        gc.disable()  # миллионы узлов AST живут до конца обхода: циклический сбор только тормозит
        try:
            return _Builder(root, paths).build()
        finally:
            if was:
                gc.enable()

    def kind(self, path):
        if path not in self.tree.files:
            return None
        return TEST if _is_test(path) else PY if path in self.py else OTHER

    def _known(self, path):
        """Файл в карте: от него что-то зависит, или лежит в каталоге, который кто-то читает.
        Файла может не быть в карте (новый) — тогда решает каталог над ним; "/" — весь репозиторий."""
        return path in self.rev or any(prefix == "/" or path.startswith(prefix) for prefix, _ in self.dir_users)

    def _direct(self, path):
        """Зависят от path напрямую. Нового файла нет в карте — его читают те, кто обходит каталог над ним."""
        direct = set(self.rev.get(path, ()))
        direct.update(src for prefix, src in self.dir_users if prefix == "/" or path.startswith(prefix))
        return sorted(direct)

    def _upstream(self, start):
        """Поиск вширь назад по рёбрам: {файл: от кого пришли}; у стартовых — None."""
        prev = {src: None for src in start}
        order = list(prev)
        for cur in order:
            for nxt in sorted(self.rev.get(cur, ())):
                if nxt not in prev:
                    prev[nxt] = cur
                    order.append(nxt)
        return prev

    @staticmethod
    def _chain(test, path, prev):
        chain, node = [test], prev[test]
        while node is not None:
            chain.append(node)
            node = prev[node]
        return " → ".join(chain + [path])

    def readers(self, path):
        """Тесты, зависящие от path: {тест: цепочка зависимостей}."""
        prev = self._upstream(self._direct(path))
        return {test: self._chain(test, path, prev) for test in self.tests if test in prev}

    def _uncertain_tests(self):
        """Тесты, в чьей карте есть неразрешённое: выбираются при любом изменении."""
        if self._uncertain is None:
            out = {}
            for path, whys in sorted(self.unknown.items()):
                reason = f"в карте теста неразрешённое — {path}: {'; '.join(whys)}"
                for test in sorted(set(self.readers(path)) | ({path} if _is_test(path) else set())):
                    out.setdefault(test, reason)
            self._uncertain = out
        return self._uncertain

    def _rule(self, status, path):
        """Почему такой изменённый файл всегда даёт полный набор."""
        name = path.rsplit("/", 1)[-1]
        if status == "D":
            return f"{path}: файл удалён"
        if name in FULL_NAMES or (name == "__init__.py" and path.rpartition("/")[0] in TEST_DIRS) \
                or path.startswith(FULL_PREFIXES):
            return f"{path}: меняет запуск или проверки всего набора"
        if self.kind(path) is None and not (self.root / path).exists():
            return f"{path}: файла нет в репозитории"
        return None

    def select(self, changed) -> Selection:
        """changed — пути или пары (статус git, путь)."""
        pairs = sorted({item if isinstance(item, tuple) else ("M", item) for item in changed})
        why, reasons = [], defaultdict(set)
        for status, path in pairs:
            self._take(status, path, why, reasons)
        if pairs and not why:
            for test, reason in self._uncertain_tests().items():
                reasons[test].add(reason)
        return self._result(why, reasons)

    def _take(self, status, path, why, reasons):
        """Один изменённый файл: полный набор, сам тест или те, кто его читает.
        Python-модуль без читателей — известен карте сам по себе; прочий файл обязан иметь читателя."""
        rule = self._rule(status, path)
        found = {} if rule else self.readers(path)
        for test, chain in found.items():
            reasons[test].add(chain)
        if rule:
            why.append(rule)
        elif self.kind(path) == TEST:
            reasons[path].add("изменён сам")
        elif self.kind(path) != PY and not self._known(path):
            why.append(f"{path}: файл вне карты — его не читает ни один тест")

    def _result(self, why, reasons) -> Selection:
        """Полный набор — все тесты и причины; иначе — выбранные с объяснениями."""
        if why:
            return Selection(self.tests, {}, True, sorted(set(why)), len(self.tests))
        return Selection(sorted(reasons), {t: sorted(v) for t, v in sorted(reasons.items())}, False, [],
                         len(self.tests))


# --- наблюдение полного прогона ----------------------------------------------------------------------------------

FAILED_ENV = "TEST_SELECT_FAILED"  # куда плагин пишет отчёт; переменной нет — плагин молчит
REPORT_ENV = "TEST_SELECT_REPORT"  # место отчёта в RUNNER_TEMP: его задаёт ci.yml шагу pytest и заданию наблюдения
RUN_ENV = ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")  # прогон, в котором пишет плагин: их значения идут в отчёт
FETCH_DEPTH = 200  # коммитов ветки приносит однократный fetch мелкого чекаута
NO_REPORT = "отчёта полного прогона нет (pytest не стартовал или отчёт не дошёл) — наблюдения нет"  # файла или отметки начала нет
FOREIGN = "отчёт не от этого прогона (в нём другой run id или attempt либо отметки нет) — наблюдения нет"
UNFINISHED = "предупреждение: селектор не посчитан: сессия pytest не завершилась"  # отметка есть, итога нет
MERGED = ("предупреждение: селектор не посчитан: наблюдаемое дерево уже в {} (PR слили до наблюдения или у ветки "
          "нет своих коммитов) — diff пуст")
_failed, _collect_errors = set(), set()


def _run() -> dict:
    """Отметка прогона для отчёта: run_id и run_attempt — значения GITHUB_RUN_ID и GITHUB_RUN_ATTEMPT. По ней
    наблюдение (observe) отличает отчёт прогона, чей артефакт оно скачало, от отчёта прошлого запуска на том же
    раннере или другой попытки того же прогона. Отметка — только целиком: нет обеих переменных (плагин вне
    Actions) или нет хоть одной — ключей в отчёте нет, и такой отчёт наблюдение отвергает."""
    values = [os.environ.get(name) for name in RUN_ENV]
    return dict(zip(("run_id", "run_attempt"), values)) if all(values) else {}


def _write(report: dict) -> None:
    """Отчёт заменяется целиком и атомарно: отметка начала сессии, раз записанная, не пропадает. Каталог под
    отчёт заводит сам плагин: место в RUNNER_TEMP фиксированное, и его никто не создаёт заранее."""
    path = os.environ.get(FAILED_ENV)
    if not path:
        return
    if folder := os.path.dirname(path):
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(report, fh)
    os.replace(tmp, path)


def pytest_sessionstart(session):
    """Отметка начала сессии: по ней наблюдение отличает «pytest стартовал» от «слота не дали, отказ по
    аргументам». Как у остальных хуков плагина, ничего не бросает: исключение в хуке — INTERNALERROR
    у pytest, то есть чужой код возврата полного набора. Отметка прогона стоит уже здесь: оборванная сессия —
    тоже отчёт этого прогона."""
    try:
        _write({**_run(), "started": True})
    except Exception:
        pass


def pytest_collectreport(report):
    """Ошибка сбора: тесты этого запуска не шли, отчётов по ним не будет — наблюдение неполно."""
    try:
        if report.failed:
            _collect_errors.add(report.nodeid)
    except Exception:
        pass


def pytest_runtest_logreport(report):
    """Плагин полного прогона — tools/test_select.py, подключённый через -p (так делает .github/checks/
    run_tests.py). Как у pytest --lf: упавший остаётся, прошедший или пропущенный снимается. Не бросает
    ничего: исключение в хуке — INTERNALERROR у pytest, то есть чужой код возврата полного набора."""
    try:
        if (report.when == "call" and report.passed) or report.skipped:
            _failed.discard(report.nodeid)
        elif report.failed:
            _failed.add(report.nodeid)
    except Exception:
        pass


def pytest_sessionfinish(session, exitstatus):
    """Пишет итог сессии, только если задан FAILED_ENV; код возврата сессии не трогает. Не записалось —
    в отчёте остаётся отметка начала, и наблюдение скажет, что сессия не дошла до итога."""
    try:
        _write({**_run(), "started": True, "failed": sorted(_failed), "collect_errors": sorted(_collect_errors),
                "exitstatus": int(exitstatus)})
    except Exception:
        pass


def read_report(report) -> dict | None:
    """Отчёт плагина: None — отчёта нет (файла нет или отметки начала сессии в нём нет); словарь с одной
    отметкой — сессия оборвана до итога; иначе в нём failed, collect_errors и exitstatus."""
    if not report:
        return None
    try:
        with open(report, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("started") is True else None


def from_run(data: dict, run) -> bool:
    """Отчёт написан в прогоне run = (run_id, run_attempt) — значения его GITHUB_RUN_ID и GITHUB_RUN_ATTEMPT
    плагин ставит в отчёт. Отметки в отчёте нет или она другая — отчёт чужой: прошлый запуск на том же раннере,
    другая попытка того же прогона, плагин без отметки."""
    return (data.get("run_id"), data.get("run_attempt")) == tuple(run)


def failed_files(nodeids, tests) -> list[str]:
    """Файлы упавших тестов по nodeid отчёта плагина; файл не опознан — nodeid."""
    files = [nodeid.split("::", 1)[0] for nodeid in nodeids]
    return sorted(set(path if path in tests else nodeid for path, nodeid in zip(files, nodeids)))


def _outcome(data: dict) -> tuple[list[str], list[str], int]:
    """Итог сессии: (nodeid упавших, файлы с ошибками сбора, код возврата pytest). Не похож на отчёт плагина —
    исключение: «ничего не упало» из этого не следует."""
    failed, errors, code = (data.get(key) for key in ("failed", "collect_errors", "exitstatus"))
    if not (isinstance(failed, list) and isinstance(errors, list) and isinstance(code, int)
            and all(isinstance(item, str) for item in [*failed, *errors])):
        raise ValueError("отчёт упавших не похож на отчёт плагина")
    return failed, errors, code


def _incomplete(errors: list[str], code: int) -> str:
    """Почему список упавших не полон: ошибки сбора (тесты не шли) или код возврата, с которым набор не дошёл
    до конца (2 — прерывание, 3 — внутренняя ошибка, 4 — аргументы, 5 — тестов не собрано)."""
    if errors:
        return "ошибки сбора: " + ", ".join(errors)
    return "" if code in (0, 1) else f"pytest завершился с кодом {code}"


def _changed(root: pathlib.Path, base: str) -> tuple[str, list[tuple[str, str]]]:
    """Diff от merge-base(base, HEAD): (sha основания, [(статус git, путь)]). Самой base нет в чекауте (мелкий
    клон) — один раз приносим `origin/<ветка>` глубиной FETCH_DEPTH и спрашиваем снова; таймаут — как у любого git
    карты, 60 с. Fetch не прошёл — BaseUnavailable; общая история есть не у всяких base и HEAD, и принести её
    нельзя: NoHistory, без повторных попыток."""
    try:
        return changed_since(root, base)
    except NoHistory:
        raise  # base на месте, общего предка нет: приносить нечего
    except SelectError:
        remote, _, branch = base.partition("/")
        if remote != "origin" or not branch:
            raise
        try:
            _git(root, "fetch", "--no-tags", f"--depth={FETCH_DEPTH}", remote, branch)
            return changed_since(root, base)
        except NoHistory:
            raise
        except SelectError as second:
            raise BaseUnavailable(str(second)) from second


def _head(root: pathlib.Path) -> str:
    """HEAD наблюдаемого дерева. Основание (merge-base) совпало с ним — дерево уже целиком в base, diff пуст."""
    return _git(root, "rev-parse", "HEAD").decode("utf-8", "replace").strip()


def observe(root: pathlib.Path, report=None, base: str = "origin/main", *, run) -> list[str]:
    """Строки для GITHUB_STEP_SUMMARY: что выбрал бы селектор для diff от merge-base(base, HEAD) и что
    упало вне этого выбора (report — отчёт плагина полного прогона, полученный артефактом; run — прогон, за
    который его приняли: (run_id, run_attempt)). Одна строка вместо наблюдения, когда: отчёта нет (pytest не
    стартовал или отчёт не дошёл); отчёт чужой (отметка прогона другая или её нет — from_run); сессия
    оборвана; наблюдаемое дерево уже целиком в base — diff пуст, потому что PR слили до наблюдения (наблюдение
    идёт после завершения прогона) или у ветки нет своих коммитов; base нет в чекауте и принести её не вышло,
    либо общей истории нет — предупреждение. Прочая ошибка git, карты или отчёта — исключение: вызывающий
    превращает его в предупреждение, полный набор от него не зависит."""
    data = read_report(report)
    if data is None:
        return [NO_REPORT]
    if not from_run(data, run):
        return [FOREIGN]
    if "failed" not in data:
        return [UNFINISHED]
    nodeids, errors, code = _outcome(data)
    try:
        fork, changed = _changed(root, base)
    except BaseUnavailable:
        return [f"предупреждение: селектор не посчитан: merge-base с {base} недоступен, однократный fetch не помог"]
    except NoHistory:
        return [f"предупреждение: селектор не посчитан: нет истории для сравнения с {base}"]
    if fork == _head(root):
        return [MERGED.format(base)]
    graph = Graph.build(root, tracked(root))
    sel = graph.select(changed)
    outside = sorted(set(failed_files(nodeids, graph.tests)) - set(sel.selected))
    head = f"селектор выбрал бы {len(sel.selected)} из {sel.total} файлов; "
    if reason := _incomplete(errors, code):
        head += f"наблюдение неполно: {reason}" + (f"; упавшие вне выбора: {outside}" if outside else "")
    else:
        head += f"упавшие вне выбора: {outside}"
    tail = f"изменено файлов от merge-base с {base}: {len(changed)}"
    if sel.full:
        tail += f"; полный набор: {'; '.join(sel.why_full)}"
    return [head, tail]
# --- CLI ----------------------------------------------------------------------------------------------------------


def _path_args(root, items, known):
    """Аргументы --path → ([(статус, путь)], файлы, которых нет в индексе).
    Каталог — все файлы под ним, из индекса и новые; путь вне карты берётся с диска как есть."""
    pairs, on_disk = [], []
    for item in items:
        rel = _relative(root, item)
        found = _folder_files(root, rel, known) if (root / rel).is_dir() else [rel]
        pairs += [("M", p) for p in found]
        on_disk += [p for p in found if p not in known and (root / p).is_file()]
    return pairs, on_disk


def _relative(root, item):
    path = pathlib.Path(item)
    return os.path.relpath(path, root) if path.is_absolute() else path.as_posix()


def _folder_files(root, folder, known):
    """Файлы каталога: из индекса и новые (не игнорируемые git)."""
    prefix = "" if folder == "." else folder + "/"
    return [p for p in known if p.startswith(prefix)] + _untracked(root, folder)


def _untracked(root, folder):
    """Новые файлы каталога, ещё не добавленные в индекс (игнорируемые git не считает)."""
    out = _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", folder)
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def _parser():
    parser = argparse.ArgumentParser(prog="test_select.py", description="Какие тесты затрагивают изменения.")
    parser.add_argument("--root", default=".", help="корень репозитория (по умолчанию текущий каталог)")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--path", action="append", nargs="+", metavar="ПУТЬ", help="изменённые файлы; можно повторять")
    source.add_argument("--base", metavar="REF", help="изменённые файлы: git diff --name-only REF...HEAD")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    root = pathlib.Path(args.root).resolve()
    try:
        known = tracked(root)
        if args.base:
            changed, on_disk = changed_since(root, args.base)[1], []
        else:
            changed, on_disk = _path_args(root, [p for group in args.path for p in group], known)
        graph = Graph.build(root, [*known, *on_disk])
        data, code = to_json(graph.select(changed)), 0
    except Exception as exc:  # сломавшийся селектор отвечает «полный набор», а не тишиной
        data = {"selected": [], "reason": {}, "full": True, "why_full": [f"ошибка селектора: {exc}"], "total": 0}
        code = 1
    print(json.dumps(data, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
