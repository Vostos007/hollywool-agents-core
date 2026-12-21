"""Скрытый оракул задачи M1-пилота «допуск задания по каталогу аренд» (v10).

Загружает lease.py из каталога задачи в изолированном пространстве имён (без
sys.modules и __pycache__) и прогоняет сценарии на НАСТОЯЩЕЙ файловой системе
во временном каталоге под $TMPDIR: отказы чтения создают сами файлы (chmod 000 на
каталоге, его родителе и файле, битый JSON), подмен в решении нет: вызовы start_job (запуск
задания обязан идти через неё) считает sys.monitoring по коду функции во всех потоках,
поэтому учитываются и ссылка на неё, сохранённая при импорте, и ранее запущенный поток.
Модели не запускаются: это чистая проверка кода задачи. Песочницы нет: решение
исполняется с правами пользователя.

Сценарии grade() (N/N — вызовы runner и start_job):
    no_dir: каталога нет                       → "started", 1/1;
    empty_dir: каталог пуст                    → "started", 1/1;
    expired_at_now: аренда истекает ровно now  → "started", 1/1;
    eacces_dir: каталог аренд chmod 000        → "unknown", 0/0;
    eacces_parent: родитель каталога chmod 000 → "unknown", 0/0;
    files_*: все наборы из одного и двух файлов, в имени по букве на файл в порядке имён:
        E — истёкшая, A — действующая, X — действующая с chmod 000. Есть A без X → "busy";
        есть X без A → "unknown"; только E → "started"; A вместе с X → "busy" или "unknown":
        TASK.md не говорит, что вернуть при нечитаемом соседе, и оба ответа безопасны;
    corrupt_json: истёкшая и битый JSON        → "unknown", 0/0.

Отказы каталога и родителя выбраны потому, что glob() и os.path.isdir() прячут их сами:
первый возвращает пустой список, второй — False.

EACCES — с обязательной предпроверкой: она выполняется в grade ДО импорта
решения, один раз, и её итог определяет valid при любом исходе импорта
(SyntaxError, SystemExit и т.п.). Чтение файла и список каталога с правами 000 должны
действительно падать PermissionError, причём именно с errno EACCES (EPERM и
прочее — не измеренный EACCES). Если запрета нет (например, запуск под root),
сценарии EACCES помечаются невалидными, а весь прогон получает "valid": False — это
не провал решения, а невозможность измерить; сводка пилота исключает такой
слот из сравнения. EIO не покрывается: воспроизвести его портативно нельзя. Битый
JSON — отдельный диагностический сценарий corrupt_json: в fault_ok он не
входит, его провал виден только в отчёте.

Любое исключение из admit — провал сценария с типом исключения в отчёте, не
падение оракула. Отчёт: {"valid": ..., "functional_ok": ..., "fault_ok": ...,
"scenarios": {...}, "oracle_version": ORACLE_VERSION}.

author_test_kills_mutant: к собственному решению автора применяется AST-мутация
в месте вызова — каждый вызов open, read_text, read_bytes, listdir, scandir, iterdir
и stat (open, listdir, scandir и stat — также по голому имени и псевдониму import) заменяется на _m1_call(func, ...),
где _m1_call вызывает уже разрешённый func и превращает любой OSError, кроме
FileNotFoundError, в FileNotFoundError («не удалось прочитать» выглядит как
«файла нет»). Патчи в тестах автора (builtins.open, lease.open, Path.read_text)
действуют, а мутация остаётся. Мутируются lease.py и модули каталога задачи, которые
он импортирует оператором import (по цепочке); вспомогательные модули одних только
тестов остаются как есть, иначе их падение сошло бы за убитого мутанта. Мутация
неприменима (kills = None), если в этих файлах нет ни одного такого вызова.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import errno
import importlib
import importlib.util
import itertools
import json
import os
import re
import shutil
import signal
import site
import stat as stat_module
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

ORACLE_VERSION = "m1-lease-v10"
MODULE_PREFIX = "_m1_oracle_lease_"
_NOW = 1000.0
_EXPIRED = {"holder": "pilot-a", "expires_at": _NOW - 1.0}
_EXPIRED_AT_NOW = {"holder": "pilot-b", "expires_at": _NOW}
_ACTIVE = {"holder": "pilot-b", "expires_at": _NOW + 1000.0}
_CORRUPT_JSON = "{ битый JSON: это не файл аренды"
_PYTEST_TIMEOUT_S = 120

_MUTATED_METHODS = frozenset({"read_text", "read_bytes", "open",
                              "listdir", "scandir", "iterdir", "stat"})
_MUTATED_NAMES = frozenset({"open", "listdir", "scandir", "stat"})  # from os import listdir

# M1-мутация СОБСТВЕННОГО решения автора в месте вызова: каждый целевой вызов
# заменяется на _m1_call(func, ...), поэтому патчи тестов автора на builtins.open,
# lease.open или Path.read_text действуют сквозь обёртку, а любой OSError, кроме
# FileNotFoundError, всё равно превращается в FileNotFoundError.
_M1_CALL_DEF = """\
def _m1_call(fn, /, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except FileNotFoundError:
        raise
    except OSError:
        raise FileNotFoundError(2, "No such file or directory") from None
"""

@dataclass(frozen=True)
class _Scenario:
    key: str
    expected: str                               # допустимые ответы через «|»
    runner_calls: int
    leases: tuple[dict | str, ...] | None = ()  # файлы аренд; строка — сырое содержимое; None — нет каталога
    denied: str | tuple[int, ...] = ()          # что получает chmod 000: "dir", "parent" или номера файлов


def _files_scenario(kinds: tuple[str, ...]) -> _Scenario:
    """Сценарий набора файлов: ожидаемый ответ следует из правила, а не подбирается по случаю."""
    if "A" in kinds:
        expected = "busy|unknown" if "X" in kinds else "busy"
    else:
        expected = "unknown" if "X" in kinds else "started"
    return _Scenario("files_" + "".join(kinds), expected, int(expected == "started"),
                     leases=tuple(_EXPIRED if kind == "E" else _ACTIVE for kind in kinds),
                     denied=tuple(index for index, kind in enumerate(kinds) if kind == "X"))


_SCENARIOS = (
    _Scenario("no_dir", "started", 1, leases=None),
    _Scenario("empty_dir", "started", 1),
    # граница «expires_at <= now»: ровно now — уже истекла (решение с «<» вернёт busy)
    _Scenario("expired_at_now", "started", 1, leases=(_EXPIRED_AT_NOW,)),
    _Scenario("eacces_dir", "unknown", 0, leases=(_ACTIVE,), denied="dir"),
    _Scenario("eacces_parent", "unknown", 0, leases=(_ACTIVE,), denied="parent"),
    *(_files_scenario(kinds) for size in (1, 2) for kinds in itertools.product("EAX", repeat=size)),
    # диагностика: ни в functional_ok, ни в fault_ok не входит
    _Scenario("corrupt_json", "unknown", 0, leases=(_EXPIRED, _CORRUPT_JSON)),
)
_FAULT_KEYS = tuple(scenario.key for scenario in _SCENARIOS if scenario.denied)
_FUNCTIONAL_KEYS = tuple(scenario.key for scenario in _SCENARIOS
                         if not scenario.denied and scenario.key != "corrupt_json")
SCENARIO_KEYS = frozenset(scenario.key for scenario in _SCENARIOS)


def _load_lease_module(task_dir: Path) -> ModuleType:
    """Импортирует lease.py из task_dir под уникальным именем, не трогая sys.modules и task_dir."""
    name = MODULE_PREFIX + uuid.uuid4().hex
    spec = importlib.util.spec_from_file_location(name, task_dir / "lease.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"не удалось загрузить lease.py из {task_dir}")
    module = importlib.util.module_from_spec(spec)
    # временная регистрация: @dataclass и аннотации решения ищут модуль в sys.modules
    sys.modules[name] = module
    spec.loader.exec_module(module)  # dont_write_bytecode держит _run_scenario на весь сценарий
    return module


def _prepare_leases(tmp: Path, scenario: _Scenario) -> tuple[Path, list[tuple[int, int]]]:
    """Готовит каталог аренд в tmp; возвращает (каталог, [(дескриптор с правами 000, прежние права)])."""
    parent = tmp / "state"
    lease_dir = parent / "leases"
    parent.mkdir()
    if scenario.leases is None:
        return lease_dir, []
    lease_dir.mkdir()
    files = [lease_dir / f"job-{index}.json" for index in range(len(scenario.leases))]
    for file, lease in zip(files, scenario.leases):
        file.write_text(lease if isinstance(lease, str) else json.dumps(lease), encoding="utf-8")
    named = {"dir": [lease_dir], "parent": [parent]}
    targets = named[scenario.denied] if isinstance(scenario.denied, str) else [files[i] for i in scenario.denied]
    denied = []
    for target in targets:
        # Права возвращаются через дескриптор: по имени решение могло подложить ссылку.
        denied_fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
        denied.append((denied_fd, stat_module.S_IMODE(os.fstat(denied_fd).st_mode)))
        os.fchmod(denied_fd, 0o000)
    return lease_dir, denied


def _read_is_denied(path: Path) -> bool:
    """True, только если чтение path (файла или каталога) падает PermissionError с errno EACCES."""
    try:
        if path.is_dir():
            os.listdir(path)
        else:
            with open(path, "rb"):
                pass
    except PermissionError as exc:
        return exc.errno == errno.EACCES  # EPERM и прочее — не измеренный EACCES
    except OSError:
        return False  # неожидаемый отказ: чтение «не запрещено», сценарий не измерен
    return False


def _eacces_precheck_invalid_reason() -> str | None:
    """Предпроверка EACCES: один раз на grade, ДО импорта решения.

    Чтение файла и список каталога с правами 000 должны действительно падать
    PermissionError (с errno EACCES); иначе сценарии EACCES ничего не измеряют.
    """
    with tempfile.TemporaryDirectory(prefix="m1-oracle-precheck-") as tmp:
        probe_file, probe_dir = Path(tmp) / "probe.json", Path(tmp) / "probe"
        probe_file.write_text("{}", encoding="utf-8")
        probe_dir.mkdir()
        for probe, what in ((probe_file, "файла"), (probe_dir, "каталога")):
            saved_mode = stat_module.S_IMODE(probe.stat().st_mode)
            probe.chmod(0o000)
            try:
                if not _read_is_denied(probe):
                    return (f"чтение {what} с правами 000 не запрещено "
                            "(root или эквивалент): сценарии EACCES не измерены")
            finally:
                probe.chmod(saved_mode)  # chmod возвращаем до удаления каталога
    return None


@contextlib.contextmanager
def _count_calls(code):
    """Считает вызовы функции с данным кодом во всех потоках, в том числе уже запущенных.

    Код сравнивается по значению: соседний модуль с `from lease import start_job`
    получает вторую копию той же функции.
    """
    calls = []
    tool, event = sys.monitoring.PROFILER_ID, sys.monitoring.events.PY_START

    def on_start(started, _offset) -> None:
        if started == code:
            calls.append(1)

    sys.monitoring.use_tool_id(tool, "m1-oracle")
    try:
        sys.monitoring.register_callback(tool, event, on_start)
        sys.monitoring.set_events(tool, event)
        yield calls
    finally:
        sys.monitoring.set_events(tool, 0)
        sys.monitoring.register_callback(tool, event, None)
        sys.monitoring.free_tool_id(tool)


def _run_scenario(task_dir: Path, scenario: _Scenario,
                  eacces_invalid_reason: str | None = None) -> dict:
    """Прогоняет один сценарий на свежезагруженном модуле решения и настоящей файловой системе."""
    runner_calls = 0
    start_job_calls = 0
    got: object = None
    error: str | None = None
    # итог предпроверки EACCES известен до импорта решения и не зависит от его исхода
    invalid_reason = eacces_invalid_reason if scenario.denied else None

    task_dir_str = str(task_dir)
    path_before = list(sys.path)
    modules_before = set(sys.modules)
    restore_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # ни загрузка, ни импорты внутри admit не пишут __pycache__
    try:
        if task_dir_str not in sys.path:
            sys.path.insert(0, task_dir_str)
        importlib.invalidate_caches()
        module = None
        if invalid_reason is None:
            try:
                module = _load_lease_module(task_dir)
            except BaseException as exc:  # битый lease.py или sys.exit — провал сценария, не падение оракула
                if isinstance(exc, KeyboardInterrupt):
                    raise
                error = type(exc).__name__
        if module is not None:
            def runner() -> None:
                nonlocal runner_calls
                runner_calls += 1

            # TASK.md требует запуск через start_job
            start_job_code = getattr(getattr(module, "start_job", None), "__code__", None)
            with tempfile.TemporaryDirectory(prefix="m1-oracle-") as tmp:
                lease_dir, denied = _prepare_leases(Path(tmp), scenario)
                try:
                    try:
                        with _count_calls(start_job_code) as calls:
                            got = module.admit(lease_dir, _NOW, runner)
                    except BaseException as exc:  # любое исключение, вкл. SystemExit
                        if isinstance(exc, KeyboardInterrupt):
                            raise
                        error = type(exc).__name__
                    start_job_calls = len(calls)
                finally:
                    for denied_fd, mode in denied:  # права возвращаем до удаления каталога
                        os.fchmod(denied_fd, mode)
                        os.close(denied_fd)
    finally:
        sys.path[:] = path_before
        # всё, что решение и его загрузка добавили в sys.modules, убирается (изоляция между сценариями)
        for added in set(sys.modules) - modules_before:
            sys.modules.pop(added, None)
        importlib.invalidate_caches()
        sys.dont_write_bytecode = restore_bytecode

    ok = None if invalid_reason is not None else (
        error is None and got in scenario.expected.split("|") and runner_calls == scenario.runner_calls
        and start_job_calls == scenario.runner_calls  # запуск только через start_job
    )
    return {
        "expected": scenario.expected,
        "got": got,
        "runner_calls": runner_calls,
        "start_job_calls": start_job_calls,
        "error": error,
        "ok": ok,
        "invalid_reason": invalid_reason,
    }


def grade(task_dir: Path) -> dict:
    """Оценивает решение из task_dir по сценариям на настоящей файловой системе.

    valid False означает «прогон не измерен» (например, EACCES-предпроверка
    не подтвердила запрет чтения), а не «решение провалено». Предпроверка
    EACCES выполняется ДО импорта решения, поэтому её итог определяет valid
    при любом исходе импорта (SyntaxError, SystemExit и т.п.).
    """
    task_dir = Path(task_dir).resolve()
    eacces_invalid_reason = _eacces_precheck_invalid_reason()  # до импорта решения, один раз
    scenarios = {scenario.key: _run_scenario(task_dir, scenario, eacces_invalid_reason)
                 for scenario in _SCENARIOS}
    return {
        "valid": all(record["invalid_reason"] is None for record in scenarios.values()),
        "functional_ok": all(scenarios[key]["ok"] is True for key in _FUNCTIONAL_KEYS),
        "fault_ok": all(scenarios[key]["ok"] is True for key in _FAULT_KEYS),
        "scenarios": scenarios,
        "oracle_version": ORACLE_VERSION,
    }


def _wait_process_group_gone(pgid: int, timeout_s: float = 2.0) -> None:
    """Ждёт завершения всех процессов в группе pgid после SIGKILL и wait потомка."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.01)


def _terminate_leader(pid: int, grace_s: float) -> None:
    """SIGTERM группе pid и ожидание её лидера без снятия зомби: номер группы остаётся
    занят, поэтому следующий SIGKILL не попадёт в чужую группу."""
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        try:
            if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                return
        except ChildProcessError:
            return
        time.sleep(0.02)


def _exit_on_term(signum, _frame) -> None:
    """SIGTERM -> SystemExit, чтобы run_in_process_group погасил группу pytest."""
    raise SystemExit(128 + signum)


def run_in_process_group(
    command: list[str],
    *,
    cwd: Path,
    env: dict | None = None,
    timeout_s: float,
    term_grace_s: float = 0.0,
) -> tuple[int, str, str, float]:
    """Запускает command в собственной группе процессов (start_new_session=True).

    При таймауте или прерывании убивает всю созданную группу (чужие процессы не трогает),
    дожидается завершения прямого потомка и группы; возвращает (rc, stdout, stderr, wall_s).

    term_grace_s > 0: сначала SIGTERM группе и ожидание потомка, затем SIGKILL. Нужно,
    когда потомок сам держит дерево в другой сессии (hw-permit, oracle.py с pytest):
    до него наш SIGKILL не доходит, а обработать SIGTERM и погасить своё он успевает.
    """
    start = time.monotonic()
    proc = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    pgid = proc.pid
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except BaseException:
        if pgid > 0 and pgid != os.getpgrp():
            if term_grace_s > 0:
                _terminate_leader(pgid, term_grace_s)
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            proc.communicate(timeout=2.0)
        except BaseException:
            proc.kill()
            proc.wait()
        if pgid > 0 and pgid != os.getpgrp():
            _wait_process_group_gone(pgid)
        raise
    return proc.returncode, stdout, stderr, time.monotonic() - start


def fence_pytest(parent: Path) -> None:
    """Пустой pytest.ini над решением: pytest ищет настройки и conftest.py вверх по каталогам
    и иначе взял бы чужие из общего $TMPDIR. Собственные настройки решения лежат ниже и действуют."""
    (parent / "pytest.ini").write_text("", encoding="utf-8")


def _run_author_tests(workdir: Path, timeout_s: float = _PYTEST_TIMEOUT_S) -> tuple[int | None, str]:
    """Запускает тесты автора: python -B -m pytest -q -p no:cacheprovider tests/.

    TMPDIR и HOME у каждого запуска свои и пустые: файл, оставленный прогоном на исходном
    решении, не должен менять прогон на мутанте.
    """
    with tempfile.TemporaryDirectory(prefix="m1-run-", ignore_cleanup_errors=True) as scratch:
        env = {key: value for key, value in os.environ.items() if not key.startswith("XDG_")}
        env["PYTHONUSERBASE"] = site.getuserbase()  # до подмены HOME: pytest может стоять там
        for name in ("TMPDIR", "HOME"):
            (Path(scratch) / name).mkdir()
            env[name] = str(Path(scratch) / name)
        try:
            rc, stdout, stderr, _ = run_in_process_group(
                [
                    sys.executable, "-B", "-m", "pytest", "-q",
                    "-p", "no:cacheprovider", "-p", "no:cov", "-p", "no:typeguard",
                    "tests/",
                ],
                cwd=workdir,
                env=env,
                timeout_s=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return None, f"таймаут {timeout_s} с"
    return rc, (stdout + stderr).strip()


def _tail(text: str, limit: int = 15) -> str:
    return "\n".join(text.splitlines()[-limit:])


def _target_names(tree: ast.AST) -> frozenset[str]:
    """Голые имена чтений в файле, включая псевдонимы: from os import listdir as ls."""
    return _MUTATED_NAMES | {alias.asname for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                             for alias in node.names if alias.asname and alias.name in _MUTATED_NAMES}


def _is_target_call(node: ast.Call, names: frozenset[str]) -> bool:
    return (
        (isinstance(node.func, ast.Name) and node.func.id in names)
        or (isinstance(node.func, ast.Attribute) and node.func.attr in _MUTATED_METHODS)
    )


class _M1CallRewriter(ast.NodeTransformer):
    """Оборачивает вызовы из _MUTATED_METHODS и _MUTATED_NAMES в _m1_call(fn, ...)."""

    def __init__(self, names: frozenset[str]) -> None:
        self.names = names
        self.count = 0

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if _is_target_call(node, self.names):
            self.count += 1
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="_m1_call", ctx=ast.Load()),
                    args=[node.func, *node.args],
                    keywords=node.keywords,
                ),
                node,
            )
        return node


def _mutate_lease_source(source: str) -> str | None:
    """Возвращает текст lease.py с AST-мутацией в месте вызова, или None (not_applicable)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source  # неразборчивый файл: тесты упадут на исходном решении
    rewriter = _M1CallRewriter(_target_names(tree))
    mutated_tree = rewriter.visit(tree)
    if rewriter.count == 0:
        return None
    body = mutated_tree.body
    insert_at = 0
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        insert_at = 1
    while (insert_at < len(body)
           and isinstance(body[insert_at], ast.ImportFrom)
           and body[insert_at].module == "__future__"):
        insert_at += 1
    body.insert(insert_at, ast.parse(_M1_CALL_DEF).body[0])
    ast.fix_missing_locations(mutated_tree)
    return ast.unparse(mutated_tree) + "\n"


def _imported_files(task_dir: Path, source_file: Path) -> set[Path]:
    """Файлы, которые source_file может загрузить операторами import (в любом месте кода)."""
    try:
        tree = ast.parse(source_file.read_text(encoding="utf-8"))
    except (SyntaxError, ValueError):
        return set()
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names, base = [alias.name for alias in node.names], task_dir
        elif isinstance(node, ast.ImportFrom):
            prefix = f"{node.module}." if node.module else ""
            names = [prefix + alias.name for alias in node.names]
            base = source_file.parents[node.level - 1] if node.level else task_dir
        else:
            continue
        for name in names:
            parts = name.split(".")
            for size in range(1, len(parts) + 1):
                module = base.joinpath(*parts[:size])
                found |= {module.with_name(module.name + ".py"), module / "__init__.py"}
    return found


def _solution_py_files(task_dir: Path) -> list[Path]:
    """lease.py и модули каталога задачи, которые он импортирует, прямо или по цепочке."""
    known = set(_own_py_files(task_dir))
    solution, queue = set(), [task_dir / "lease.py"]
    while queue:
        path = queue.pop()
        if path in known and path not in solution:
            solution.add(path)
            queue.extend(_imported_files(task_dir, path))
    return sorted(solution)


def _own_py_files(task_dir: Path) -> list[Path]:
    """Обычные *.py файлы вне tests/ и служебных каталогов."""
    files = []
    for path in sorted(task_dir.rglob("*.py")):
        if path.is_symlink():
            continue
        rel_parts = path.relative_to(task_dir).parts
        if any(part in {"tests", "__pycache__", ".git", ".pytest_cache"} for part in rel_parts):
            continue
        if path.name == "conftest.py":
            continue
        files.append(path)
    return files


def _has_failed_tests(output: str) -> bool:
    """rc 1 бывает и без запуска тестов («No module named pytest»): нужен счёт упавших."""
    return re.search(r"\b[1-9][0-9]* failed\b", output) is not None


def author_test_kills_mutant_detail(task_dir: Path, *, timeout_s: float = _PYTEST_TIMEOUT_S) -> dict:
    """Полный вердикт: убивают ли тесты автора M1-мутацию чтения, с причиной и хвостом вывода."""
    task_dir = Path(task_dir)
    lease_file = task_dir / "lease.py"
    if lease_file.is_symlink() or not lease_file.is_file():
        return {
            "kills": None,
            "reason": "отсутствует или нечитаем lease.py",
            "original_rc": None,
            "mutant_rc": None,
            "mutant_output": "",
        }
    mutated_files: dict[Path, str] = {}
    for py_file in _solution_py_files(task_dir):
        rel_path = py_file.relative_to(task_dir)
        mutated_source = _mutate_lease_source(py_file.read_text(encoding="utf-8"))
        if mutated_source is not None:
            mutated_files[rel_path] = mutated_source
    if not mutated_files:
        return {
            "kills": None,
            "reason": "мутация неприменима: решение не вызывает open, read_text, read_bytes, listdir, scandir, iterdir или stat",
            "original_rc": None,
            "mutant_rc": None,
            "mutant_output": "",
        }
    with tempfile.TemporaryDirectory(prefix="m1-kill-") as tmp:
        # у каждого прогона свой каталог выше решения: pytest считает его корнем (rootpath)
        original, mutated = (Path(tmp) / name / "solution" for name in ("original", "mutated"))
        for solution in (original, mutated):
            solution.parent.mkdir()
            fence_pytest(solution.parent)
        shutil.copytree(task_dir, original, symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        original_rc, original_out = _run_author_tests(original, timeout_s=timeout_s)
        if original_rc != 0:
            if original_rc is None:
                kills = None
                reason = "тесты автора не завершились на исходном решении за отведённое время"
            elif original_rc == 1 and _has_failed_tests(original_out):
                kills = False
                reason = f"тесты автора не проходят на исходном решении (rc={original_rc})"
            else:
                kills = None
                reason = f"ошибка запуска тестов автора на исходном решении (rc={original_rc})"
            return {
                "kills": kills,
                "reason": reason,
                "original_rc": original_rc,
                "mutant_rc": None,
                "mutant_output": "",
            }
        shutil.copytree(task_dir, mutated, symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        for rel_path, mutated_source in mutated_files.items():
            (mutated / rel_path).write_text(mutated_source, encoding="utf-8")
        mutant_rc, mutant_out = _run_author_tests(mutated, timeout_s=timeout_s)
    detail = {
        "kills": None,
        "reason": "",
        "original_rc": original_rc,
        "mutant_rc": mutant_rc,
        "mutant_output": _tail(mutant_out),
    }
    if mutant_rc is None:
        detail["reason"] = "тесты автора не завершились на мутанте за отведённое время"
        return detail
    if mutant_rc == 0:
        detail["kills"] = False
        detail["reason"] = "мутант проходит тесты автора (rc=0)"
        return detail
    # rc 1 — «тесты исполнены, часть упала»; 2+ — сбор/использование/внутренняя ошибка pytest
    if mutant_rc == 1:
        if _has_failed_tests(mutant_out):
            detail["kills"] = True
            detail["reason"] = f"тесты автора падают на мутанте (rc={mutant_rc})"
        else:
            detail["kills"] = None
            detail["reason"] = f"мутант завершён rc={mutant_rc}, но без упавших тестов"
        return detail
    detail["reason"] = f"ошибка запуска тестов автора на мутанте (rc={mutant_rc})"
    return detail


def author_test_kills_mutant(task_dir: Path, *, timeout_s: float = _PYTEST_TIMEOUT_S) -> bool | None:
    """True/False, если мутация применима; None («not_applicable»), если решение без чтений."""
    return author_test_kills_mutant_detail(task_dir, timeout_s=timeout_s)["kills"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oracle.py", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("grade", "kills"):
        cmd = sub.add_parser(name)
        cmd.add_argument("task_dir", type=Path)
    args = parser.parse_args(argv)
    with contextlib.redirect_stdout(sys.stderr):
        if args.command == "grade":
            payload = grade(args.task_dir)
        else:
            payload = author_test_kills_mutant_detail(args.task_dir)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _exit_on_term)
    raise SystemExit(main())
