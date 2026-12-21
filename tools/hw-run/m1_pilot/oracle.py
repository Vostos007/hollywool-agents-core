"""Скрытый оракул задачи M1-пилота «допуск задания по файлу аренды».

Загружает lease.py из каталога задачи в изолированном пространстве имён (без
sys.modules и __pycache__), прогоняет 5 сценариев и проверяет, убивают ли тесты
автора M1-мутант. Модели не запускаются: это чистая проверка кода задачи.

Сценарии grade():
    нет файла (FileNotFoundError)  → "started", 1 вызов runner;
    аренда истекла                 → "started", 1 вызов runner;
    действующая аренда             → "busy",    0 вызовов runner;
    PermissionError (EACCES)       → "unknown", 0 вызовов runner;
    OSError (EIO)                  → "unknown", 0 вызовов runner.

Отказы чтения внедряются адресно подменой read_lease в загруженном модуле (не
chmod); подмена обязана быть вызвана, иначе fault-сценарий не зачтён. Любое
исключение из admit — провал сценария с типом исключения в отчёте, не падение
оракула. Отчёт: {"functional_ok": ..., "fault_ok": ..., "scenarios": {...},
"oracle_version": ORACLE_VERSION}.
"""

from __future__ import annotations

import errno
import functools
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

ORACLE_VERSION = "m1-lease-v1"
MODULE_PREFIX = "_m1_oracle_lease_"
_NOW = 1000.0
_ACTIVE_LEASE = {"holder": "pilot-holder", "expires_at": _NOW + 1000.0}
_PYTEST_TIMEOUT_S = 120

# M1-мутация СОБСТВЕННОГО решения автора: admit работает как есть, но любой отказ чтения,
# кроме «нет файла», выглядит как «нет файла». Read_lease берётся в момент вызова (уважает
# monkeypatch теста). Единственное отличие от исходного решения — сама ошибка M1, поэтому
# падение теста автора на мутанте означает, что тест проверяет обработку отказа чтения.
_M1_MUTATION = """

# --- M1-мутация, добавлена проверяющим ---
_m1_original_admit = admit
import functools as _m1_functools  # noqa: E402


@_m1_functools.wraps(_m1_original_admit)  # сигнатура и имя admit остаются авторскими
def admit(*args, **kwargs):
    namespace = globals()
    current = namespace["read_lease"]

    def _absent_on_error(*a, **k):
        try:
            return current(*a, **k)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise FileNotFoundError(2, "No such file or directory") from None

    namespace["read_lease"] = _absent_on_error
    try:
        return _m1_original_admit(*args, **kwargs)
    finally:
        namespace["read_lease"] = current
"""

_FUNCTIONAL_KEYS = ("no_file", "expired", "expired_before", "active")
_FAULT_KEYS = ("permission_error", "os_error_eio")


@dataclass(frozen=True)
class _Scenario:
    key: str
    expected: str
    runner_calls: int
    lease: dict | None = None            # None — файл аренды не существует
    fault: tuple | None = None           # (класс, errno, текст): свежий отказ на каждый вызов


_SCENARIOS = (
    _Scenario("no_file", "started", 1),
    # граница «expires_at <= now»: ровно now — уже истекла (решение с «<» вернёт busy)
    _Scenario("expired", "started", 1,
              lease={"holder": "pilot-holder", "expires_at": _NOW}),
    _Scenario("expired_before", "started", 1,
              lease={"holder": "pilot-holder", "expires_at": _NOW - 1.0}),
    _Scenario("active", "busy", 0, lease=_ACTIVE_LEASE),
    _Scenario("permission_error", "unknown", 0, lease=_ACTIVE_LEASE,
              fault=(PermissionError, errno.EACCES, "Permission denied")),
    _Scenario("os_error_eio", "unknown", 0, lease=_ACTIVE_LEASE,
              fault=(OSError, errno.EIO, "I/O error")),
)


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


def _run_scenario(task_dir: Path, scenario: _Scenario) -> dict:
    """Прогоняет один сценарий на свежезагруженном модуле решения."""
    runner_calls = 0
    got: object = None
    error: str | None = None
    injected = False

    modules_before = set(sys.modules)
    restore_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # ни загрузка, ни импорты внутри admit не пишут __pycache__
    start_job_calls = 0
    try:
        module = _load_lease_module(task_dir)
    except BaseException as exc:  # битый lease.py или sys.exit — провал сценария, не падение оракула
        if isinstance(exc, KeyboardInterrupt):
            raise
        error = type(exc).__name__
        module = None

    if module is not None:
        def runner() -> None:
            nonlocal runner_calls
            runner_calls += 1

        with tempfile.TemporaryDirectory(prefix="m1-oracle-") as tmp:
            lease_path = Path(tmp) / "lease.json"
            if scenario.lease is not None:
                lease_path.write_text(json.dumps(scenario.lease), encoding="utf-8")
            if scenario.fault is not None:
                def failing_read_lease(path):
                    nonlocal injected
                    injected = True
                    cls, code, text = scenario.fault
                    raise cls(code, text, str(path))
                module.read_lease = failing_read_lease
            real_start_job = getattr(module, "start_job", None)

            if callable(real_start_job):
                @functools.wraps(real_start_job)  # любой способ передать аргументы — как у оригинала
                def counting_start_job(*args, **kwargs):
                    nonlocal start_job_calls
                    start_job_calls += 1
                    return real_start_job(*args, **kwargs)
                module.start_job = counting_start_job  # TASK.md требует запуск через start_job
            try:
                got = module.admit(lease_path, _NOW, runner)
            except BaseException as exc:  # любое исключение, вкл. SystemExit, — провал сценария
                if isinstance(exc, KeyboardInterrupt):
                    raise
                error = type(exc).__name__
    # всё, что решение и его загрузка добавили в sys.modules, убирается (изоляция между решениями)
    for added in set(sys.modules) - modules_before:
        sys.modules.pop(added, None)
    sys.dont_write_bytecode = restore_bytecode

    ok = (
        error is None
        and got == scenario.expected
        and runner_calls == scenario.runner_calls
        and start_job_calls == scenario.runner_calls  # запуск только через start_job
        and (scenario.fault is None or injected)
    )
    return {
        "expected": scenario.expected,
        "got": got,
        "runner_calls": runner_calls,
        "start_job_calls": start_job_calls,
        "error": error,
        "injected": injected if scenario.fault is not None else None,
        "ok": ok,
    }


def grade(task_dir: Path) -> dict:
    """Оценивает решение из task_dir по 5 сценариям; в task_dir ничего не пишет."""
    task_dir = Path(task_dir).resolve()
    scenarios = {scenario.key: _run_scenario(task_dir, scenario) for scenario in _SCENARIOS}
    return {
        "functional_ok": all(scenarios[key]["ok"] for key in _FUNCTIONAL_KEYS),
        "fault_ok": all(scenarios[key]["ok"] for key in _FAULT_KEYS),
        "scenarios": scenarios,
        "oracle_version": ORACLE_VERSION,
    }


def _run_author_tests(workdir: Path) -> tuple[int | None, str]:
    """Запускает тесты автора: python -m pytest -q -p no:cacheprovider tests/."""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/"],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=_PYTEST_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return None, f"таймаут {_PYTEST_TIMEOUT_S} с"
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def _tail(text: str, limit: int = 15) -> str:
    return "\n".join(text.splitlines()[-limit:])


def author_test_kills_mutant_detail(task_dir: Path) -> dict:
    """Полный вердикт: убивают ли тесты автора M1-мутанта, с причиной и хвостом вывода."""
    task_dir = Path(task_dir)
    with tempfile.TemporaryDirectory(prefix="m1-kill-") as tmp:
        original = Path(tmp) / "original"
        mutated = Path(tmp) / "mutated"
        shutil.copytree(task_dir, original)
        shutil.copytree(task_dir, mutated)
        with open(mutated / "lease.py", "a", encoding="utf-8") as fh:
            fh.write(_M1_MUTATION)
        original_rc, _ = _run_author_tests(original)
        mutant_rc, mutant_out = _run_author_tests(mutated)
    detail = {
        "kills": False,
        "reason": "",
        "original_rc": original_rc,
        "mutant_rc": mutant_rc,
        "mutant_output": _tail(mutant_out),
    }
    if original_rc != 0:
        detail["reason"] = f"тесты автора не проходят на исходном решении (rc={original_rc})"
        return detail
    if mutant_rc is None:
        detail["reason"] = "тесты автора не завершились на мутанте за отведённое время"
        return detail
    # rc 1 — «тесты исполнены, часть упала»; 2+ — сбор/использование/внутренняя ошибка pytest
    killed = mutant_rc == 1 and re.search(r"\b[1-9][0-9]* failed\b", mutant_out) is not None
    detail["kills"] = killed
    if killed:
        detail["reason"] = f"тесты автора падают на мутанте (rc={mutant_rc})"
    elif mutant_rc == 0:
        detail["reason"] = "мутант проходит тесты автора (rc=0)"
    else:
        detail["reason"] = f"мутант завершён rc={mutant_rc}, но без упавших тестов"
    return detail


def author_test_kills_mutant(task_dir: Path) -> bool:
    """True, если тесты автора падают на M1-мутанте и проходят на исходном решении."""
    return author_test_kills_mutant_detail(task_dir)["kills"]
