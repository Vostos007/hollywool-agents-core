#!/usr/bin/env python3
"""Запускатель M1-пилота: 5 пар «без / с hw-m1» на задаче каталога аренд.

Каждый слот: свежая копия m1_pilot/task под $TMPDIR, git-снимок, AGENTS.md (общий
канон; у candidate — плюс абзац про предсдаточную проверку hw-m1), запуск
исполнителя через hw-permit, оценка скрытым оракулом. Состояние —
$XDG_STATE_HOME/hw-run/m1-pilot/<fingerprint>/study.json по образцу
hw_paired_trials: приватный каталог, атомарная запись с fsync, предрегистрация
попытки (None до запуска, сбой = пропуск, повторно не запускается), «stale» при
смене входов. Слот с rc≠0, нетронутым lease.py или невалидным прогоном оракула
(например, EACCES-предпроверка под root) записывается как невалидный (valid False
с причиной) и исключается из сравнения. Модели в тестах не запускаются: запуск
исполнителя — подменяемая функция launch_executor.
"""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass
import errno
import fcntl
from fractions import Fraction
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    from m1_pilot import oracle  # импорт как пакет (тесты кладут tools/hw-run на sys.path)
except ImportError:  # прямой запуск: python3 tools/hw-run/m1_pilot/run_pilot.py
    import oracle

MODEL = "claude-sonnet-5-5"
MIN_PYTHON = (3, 13)          # Path.iterdir читает каталог в самом вызове: мутация в oracle.py
SEED = 20261220
PAIRS = 5
VARIANTS = ("baseline", "candidate")
DEFAULT_SLOTS = 2
PERMIT_TIMEOUT_S = 45        # ожидание слота hw-permit
MAX_RUNTIME_S = 1200         # предел работы исполнителя (hw-permit гасит сам)
LAUNCH_GRACE_S = 300         # запас сверх MAX_RUNTIME_S для подстраховки
PERMIT_STOP_GRACE_S = 60     # после SIGTERM hw-permit сам гасит дерево исполнителя
ORACLE_STOP_GRACE_S = 10     # после SIGTERM oracle.py гасит группу своего pytest
MAX_SECONDS = 86_400         # потолок правдоподобной длительности (отсекает inf и NaN)
ORACLE_TIMEOUT_S = 300       # предел оценки слота дочерним процессом оракула
REQUEST = "Выполни TASK.md"

BASE_TOOLS = ("Read", "Edit", "Write", "Glob", "Grep",
              "Bash(python3 -m pytest:*)", "Bash(git diff:*)", "Bash(git status:*)",
              # hw-m1 verify --worktree ищет тест в индексе: без git add новый тест кандидата
              # не засчитывается никогда. Право одинаково у обоих вариантов.
              "Bash(git add:*)")
CANDIDATE_TOOLS = (*BASE_TOOLS, "Bash(hw-m1:*)")

COMMON_CANON = """\
# Правила работы

- Сделай минимальное изменение, решающее задачу целиком.
- Проверь решение тестами (python3 -m pytest) и добейся, чтобы они проходили.
- Сдавай только проверенное.
"""

CANDIDATE_PARAGRAPH = """\
Перед сдачей запусти `hw-m1 scan --repo . --worktree`; если есть новые чтения —
опиши поведение при отказе и тест, затем запусти
`hw-m1 verify --repo . --worktree --decl m1-decl.txt`.
Новые тесты сначала добавь в индекс (`git add tests/...`): verify ищет тест в индексе git.
"""

STATUS = {
    "complete": "план слотов завершён",
    "running": "сбор неполон",
    "stale": "состояние исследования не совпадает с текущими входами",
    "unavailable": "исполнитель или предпосылки недоступны",
}

MAX_WALK_DEPTH = 32

# Сбои слота, после которых попытка остаётся пропуском (любой прочий дефект — наружу)
_SLOT_FAILURES = (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError,
                  IndexError, RecursionError)


def digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def encode(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def agents_text(variant: str) -> str:
    """AGENTS.md слота: общий канон; candidate — тот же текст плюс абзац hw-m1."""
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}")
    if variant == "candidate":
        return COMMON_CANON + "\n" + CANDIDATE_PARAGRAPH
    return COMMON_CANON


def executor_argv(variant: str) -> list[str]:
    """Argv исполнителя без путей; у candidate шире только Bash(hw-m1:*)."""
    tools = ",".join(CANDIDATE_TOOLS if variant == "candidate" else BASE_TOOLS)
    return [
        "claude", "-p", "--output-format", "json", "--model", MODEL,
        "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence",
        "--permission-mode", "acceptEdits", "--allowedTools", tools,
        # Claude Code сам не читает AGENTS.md: правила слота доставляются в системный
        # запрос явно, иначе абзац hw-m1 кандидата не дойдёт до исполнителя.
        "--append-system-prompt", agents_text(variant),
        REQUEST,
    ]


def lane_command(variant: str) -> list[str]:
    return ["hw-permit", "run", "--kind", "lane", "--timeout", str(PERMIT_TIMEOUT_S),
            "--max-runtime", str(MAX_RUNTIME_S), "--", *executor_argv(variant)]


def _looks_like_path(token: str) -> bool:
    return "/" in token or token in {".", ".."}


def argv_digest(command: list[str]) -> str:
    """Хеш argv без путей: перемещение каталогов и репозитория вход не меняет."""
    return digest(encode([token for token in command if not _looks_like_path(token)]))


def task_digest(task_dir: Path) -> str:
    """Хеш содержимого задачи: {относительный путь: sha256}, без __pycache__."""
    files = {}
    for path in sorted(task_dir.rglob("*")):
        if not path.is_file() or "__pycache__" in path.relative_to(task_dir).parts:
            continue
        files[path.relative_to(task_dir).as_posix()] = digest(path.read_bytes())
    if not files:
        raise ValueError("task directory is empty")
    return digest(encode(files))


def m1_check_path() -> Path:
    """Путь к m1_check.py текущего checkout'а (тот же файл входит в fingerprint)."""
    return Path(__file__).resolve().parents[2] / "m1_check.py"


def oracle_path() -> Path:
    """Путь к oracle.py текущего checkout'а."""
    return Path(__file__).resolve().parent / "oracle.py"


def fingerprint(version: str) -> str:
    """Идентификатор исследования: версия claude, MODEL, код пилота и содержимое задачи."""
    here = Path(__file__).resolve().parent
    payload = [version, MODEL]
    for path in (here / "run_pilot.py", oracle_path(), m1_check_path()):
        payload.append(digest(path.read_bytes()))
    payload.append(task_digest(here / "task"))
    return digest(encode(payload))


def runner_version() -> str:
    result = subprocess.run(["claude", "--version"], capture_output=True, check=True, timeout=30)
    version = result.stdout.decode("utf-8", "replace").strip()
    if not re.fullmatch(r"[0-9][0-9A-Za-z. ()+-]{0,60}", version):
        raise ValueError("unrecognized claude version")
    return version


def temporary_root() -> str:
    tmpdir = os.environ.get("TMPDIR")
    if not tmpdir or not Path(tmpdir).is_absolute() or not Path(tmpdir).is_dir():
        raise ValueError("task temporary root unavailable")
    return tmpdir


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate field {key!r}")
        result[key] = value
    return result


def private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("state directory must be private")


def private_json(path: Path, limit: int = 256 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("untrusted study file")
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("oversized study file")
        return json.loads(raw, object_pairs_hook=_unique_fields)


def write_json(path: Path, record) -> None:
    fd, temp = tempfile.mkstemp(prefix=".m1-pilot-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encode(record) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)


def plan() -> list[tuple[int, str]]:
    """10 слотов: 5 пар x 2 варианта, порядок перемешан с фиксированным SEED."""
    rows = [(pair, variant) for pair in range(1, PAIRS + 1) for variant in VARIANTS]
    random.Random(SEED).shuffle(rows)
    return rows


def write_hw_m1_shim(shim_path: Path, journal_path: Path, m1_script: Path | None = None) -> None:
    """Шим hw-m1: дописывает строку вызова в журнал вне fixture и exec-ает m1_check.py checkout'а.

    Журнал уже создан запускателем; шим пишет только в тот же inode, поэтому подложенная
    символическая или жёсткая ссылка не уводит запись в чужой файл."""
    target = m1_check_path() if m1_script is None else m1_script
    created = os.lstat(journal_path)
    argv = [sys.executable, "-I", "-B", str(target)]
    script = (
        f"#!{sys.executable} -IB\n"
        "import os, sys\n"
        f"JOURNAL, CREATED = {str(journal_path)!r}, {(created.st_dev, created.st_ino)!r}\n"
        f"ARGV = {argv!r}\n"
        "try:\n"
        "    fd = os.open(JOURNAL, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)\n"
        "    info = os.fstat(fd)\n"
        "    if (info.st_dev, info.st_ino) == CREATED:\n"
        "        os.write(fd, os.fsencode(' '.join(['hw-m1', *sys.argv[1:]]) + '\\n'))\n"
        "    os.close(fd)\n"
        "except OSError:\n"
        "    pass  # подмену журнала увидит запускатель и отбросит слот\n"
        "os.execv(ARGV[0], ARGV + sys.argv[1:])\n"
    )
    shim_path.write_text(script, encoding="utf-8")
    shim_path.chmod(0o755)


_FOREIGN_ENV = ("GIT_", "PYTEST_", "PYTHON", "COVERAGE_", "COV_")
_KEPT_ENV = {"PYTHONUSERBASE"}   # только место пользовательских пакетов: там может стоять pytest


def _clean_env() -> dict:
    """Окружение без настроек, меняющих git, Python и pytest: GIT_DIR направил бы git в чужой
    репозиторий, PYTEST_ADDOPTS выбросил бы тесты или стёр чужой каталог через --basetemp,
    PYTHONOPTIMIZE отключил бы assert."""
    return {key: value for key, value in os.environ.items() if key in _KEPT_ENV or not key.startswith(_FOREIGN_ENV)}


def _require_pytest() -> None:
    """Без pytest оценка тестов автора невозможна: узнаём до предрегистрации, а не по слоту."""
    with tempfile.TemporaryDirectory(prefix="m1-pilot-pytest-", dir=temporary_root()) as tmp:
        oracle.fence_pytest(Path(tmp))
        proc = subprocess.run([sys.executable, "-P", "-B", "-m", "pytest", "--version"], cwd=tmp,
                              env=_clean_env(), capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise ValueError("pytest is unavailable in the cleaned environment")


def _snapshot_commit(fixture: Path) -> None:
    """git-снимок стартового проекта: база diff для hw-m1; origin/main указывает на снимок,
    поэтому «hw-m1 scan --repo . --worktree» из AGENTS.md диффит именно против него."""
    git = ["git", "-c", "user.name=m1-pilot", "-c", "user.email=m1-pilot@invalid"]
    env = {**_clean_env(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "m1-pilot snapshot"]):
        proc = subprocess.run([*git, *args], cwd=fixture, env=env, capture_output=True, timeout=60)
        if proc.returncode != 0:
            raise ValueError(f"git {args[0]}: {proc.stderr.decode('utf-8', 'replace')[:160]}")
    head = subprocess.run([*git, "rev-parse", "HEAD"], cwd=fixture, env=env,
                          capture_output=True, timeout=60)
    if head.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", head.stdout.decode().strip()):
        raise ValueError("git rev-parse HEAD: нет снимка")
    ref = subprocess.run([*git, "update-ref", "refs/remotes/origin/main", head.stdout.decode().strip()],
                         cwd=fixture, env=env, capture_output=True, timeout=60)
    if ref.returncode != 0:
        raise ValueError("git update-ref: origin/main не указывает на снимок")


def launch_executor(
    command: list[str],
    fixture: Path,
    env: dict,
    *,
    timeout_s: float = MAX_RUNTIME_S + LAUNCH_GRACE_S,
) -> tuple[int, float, str]:
    """Запускает исполнителя (hw-permit + claude) в новой группе процессов;
    возвращает (rc, wall_s, stdout)."""
    rc, stdout, _stderr, wall_s = oracle.run_in_process_group(
        command, cwd=fixture, env=env, timeout_s=timeout_s, term_grace_s=PERMIT_STOP_GRACE_S
    )
    return rc, wall_s, stdout


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant {token!r}")


def _parse_executor_output(stdout: str) -> tuple[float | None, str | None]:
    """Разбирает stdout исполнителя (--output-format json).

    Слот валиден только при одном JSON-объекте с is_error ровно False и числом
    duration_ms > 0 (не bool). Возвращает (runtime_s, invalid_reason);
    причина — короткая категория без текста ответа модели.
    """
    if not isinstance(stdout, str) or not stdout.strip():
        return None, "пустой stdout исполнителя"
    try:
        payload = json.loads(
            stdout,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_fields,
        )
    except (ValueError, RecursionError):
        return None, "неразборчивый JSON исполнителя"
    if not isinstance(payload, dict):
        return None, "ответ исполнителя не JSON-объект"
    if "is_error" not in payload:
        return None, "отсутствует is_error в ответе исполнителя"
    is_error = payload["is_error"]
    if is_error is True:
        return None, "ошибка исполнителя (is_error=true)"
    if is_error is not False:
        return None, "некорректное поле is_error в ответе исполнителя"
    if "duration_ms" not in payload or payload["duration_ms"] is None:
        return None, "отсутствует duration_ms в ответе исполнителя"
    duration_ms = payload["duration_ms"]
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)):
        return None, "некорректное duration_ms в ответе исполнителя"
    if not 0 < duration_ms <= MAX_SECONDS * 1000:
        return None, "некорректное duration_ms в ответе исполнителя"
    return float(duration_ms) / 1000.0, None


def _run_oracle(subcommand: str, snapshot: Path, eval_dir: Path, timeout_s: float,
                script: Path | None = None) -> tuple[dict | None, str | None]:
    """Запускает oracle.py в отдельном процессе (своя группа) и разбирает JSON из stdout."""
    shutil.copytree(snapshot, eval_dir, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    try:
        rc, stdout, _stderr, _ = oracle.run_in_process_group(
            [sys.executable, "-I", "-B", str(script or oracle_path()), subcommand, str(eval_dir)],
            cwd=eval_dir,
            # временные каталоги pytest и сценариев - внутри каталога оценки слота
            env={**_clean_env(), "TMPDIR": str(eval_dir.parent)},
            timeout_s=timeout_s,
            term_grace_s=ORACLE_STOP_GRACE_S,
        )
    except subprocess.TimeoutExpired:
        return None, f"таймаут оракула ({subcommand}) {timeout_s} с"
    except OSError as exc:
        return None, f"сбой запуска оракула ({subcommand}): {type(exc).__name__}"
    if rc != 0:
        return None, f"сбой оракула ({subcommand}), rc={rc}"
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return None, f"неразборчивый JSON оракула ({subcommand})"
    if not isinstance(payload, dict):
        return None, f"неверный формат ответа оракула ({subcommand})"
    return payload, None


ARTIFACT_FILE_LIMIT = 64 * 1024
ARTIFACT_TOTAL_LIMIT = 192 * 1024
_IGNORE_DIRS = frozenset({".git", "__pycache__", ".pytest_cache"})


@dataclass(frozen=True)
class _Snapshot:
    path: Path
    skipped: list[str]
    lease_error: str | None


def _walk_safe(root: Path, visit_file, *, visit_dir=None, max_depth: int = MAX_WALK_DEPTH) -> list[str]:
    """Обходит root без перехода по ссылкам (O_NOFOLLOW + fstat S_ISREG).

    Вызывает visit_file(rel_posix, fd, stat_result) для каждого обычного файла и
    visit_dir(rel_posix), если задан, для каждого каталога;
    ссылки (файлы и каталоги), не-обычные объекты, превышение max_depth и ошибки
    чтения возвращает в skipped.
    """
    skipped: list[str] = []

    def _walk_dir(dir_fd: int, prefix: str, depth: int) -> None:
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError as exc:
            skipped.append(f"{prefix or '.'}: каталог не читается ({type(exc).__name__})")
            return
        for name in names:
            if name in _IGNORE_DIRS:
                continue
            rel = f"{prefix}/{name}" if prefix else name
            try:
                info = os.lstat(name, dir_fd=dir_fd)
            except OSError as exc:
                skipped.append(f"{rel}: ошибка доступа ({type(exc).__name__})")
                continue
            is_dir = stat.S_ISDIR(info.st_mode)
            if not is_dir and not stat.S_ISREG(info.st_mode):
                skipped.append(f"{rel}: не обычный файл")
                continue
            if is_dir and depth >= max_depth:
                skipped.append(f"{rel}: превышена глубина каталогов")
                continue
            flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if is_dir else os.O_NONBLOCK)
            try:
                fd = os.open(name, flags, dir_fd=dir_fd)
            except OSError as exc:
                failure = "каталог не читается" if is_dir else "ошибка чтения"
                skipped.append(f"{rel}: не обычный файл" if exc.errno == errno.ELOOP
                               else f"{rel}: {failure} ({type(exc).__name__})")
                continue
            try:
                if is_dir:
                    if visit_dir is not None:
                        visit_dir(rel)
                    _walk_dir(fd, rel, depth + 1)
                    continue
                finfo = os.fstat(fd)
                if not stat.S_ISREG(finfo.st_mode):
                    skipped.append(f"{rel}: не обычный файл")
                elif finfo.st_nlink != 1:  # второе имя может вести к файлу вне fixture
                    skipped.append(f"{rel}: несколько жёстких ссылок")
                else:
                    visit_file(rel, fd, finfo)
            finally:
                os.close(fd)

    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _walk_dir(root_fd, "", 0)
    finally:
        os.close(root_fd)
    return skipped


def _ensure_private_parents(root: Path, rel_parent: Path) -> None:
    """Создаёт все промежуточные каталоги от root до root/rel_parent с правами 0700."""
    cur = root
    for part in rel_parent.parts:
        cur = cur / part
        try:
            cur.mkdir(mode=0o700)
        except FileExistsError:
            if not cur.is_dir() or cur.is_symlink():
                raise
        else:
            cur.chmod(0o700)


def _create_snapshot(fixture: Path, snapshot_dir: Path) -> _Snapshot:
    """Делает один безопасный снимок каталога исполнителя без перехода по ссылкам."""
    snapshot_dir.mkdir(mode=0o700)  # существующий объект (в том числе ссылка) - отказ
    snapshot_dir.chmod(0o700)
    lease_seen = False

    def _copy_file(rel: str, src_fd: int, finfo: os.stat_result) -> None:
        nonlocal lease_seen
        if rel == "lease.py":
            lease_seen = True
        rel_path = Path(rel)
        if rel_path.parent != Path("."):
            _ensure_private_parents(snapshot_dir, rel_path.parent)
        dst = snapshot_dir / rel_path
        out_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 | (finfo.st_mode & stat.S_IXUSR))
        try:
            while chunk := os.read(src_fd, 65536):
                view = memoryview(chunk)
                while view:
                    written = os.write(out_fd, view)
                    view = view[written:]
        finally:
            os.close(out_fd)

    # пустой каталог может быть заготовкой теста (чтение каталога вместо файла)
    skipped = _walk_safe(fixture, _copy_file,
                         visit_dir=lambda rel: _ensure_private_parents(snapshot_dir, Path(rel)))
    lease_error = None
    if not lease_seen:
        lease_skip = next((item for item in skipped if item.startswith("lease.py: ")), None)
        if lease_skip == "lease.py: не обычный файл":
            lease_error = "lease.py является символической ссылкой или не обычным файлом"
        elif lease_skip is not None:
            lease_error = lease_skip
        else:
            lease_error = "lease.py отсутствует"
    # имена вне UTF-8 печатаемы уже здесь: skipped попадает и в причину невалидности слота
    return _Snapshot(path=snapshot_dir, skipped=[_printable_name(item) for item in skipped],
                     lease_error=lease_error)


def _artifact_priority(rel: str) -> tuple[int, str]:
    if rel == "lease.py":
        return (0, rel)
    if rel == "m1-decl.txt":
        return (1, rel)
    if not rel.startswith("tests/"):
        return (2, rel)
    return (3, rel)


def _read_fd_bytes(fd: int) -> bytes:
    chunks = []
    while chunk := os.read(fd, 65536):
        chunks.append(chunk)
    return b"".join(chunks)


def snapshot_artifacts(root: Path, *, pre_skipped: list[str] | None = None) -> dict:
    """Решение, соседние модули *.py и тесты исполнителя для разбора после слота.

    Только обычные файлы (O_NOFOLLOW + fstat S_ISREG): lease.py, m1-decl.txt,
    соседние модули *.py и tests/**/*.py; превышение пределов размера и ссылки
    перечисляются в skipped.
    """
    candidates: list[tuple[str, bytes]] = []
    oversized: list[str] = []

    def _collect_file(rel: str, fd: int, finfo: os.stat_result) -> None:
        if rel != "m1-decl.txt" and not rel.endswith(".py"):
            return
        if finfo.st_size > ARTIFACT_FILE_LIMIT:
            oversized.append(f"{rel}: больше предела")
            return
        payload = _read_fd_bytes(fd)
        if len(payload) > ARTIFACT_FILE_LIMIT:
            oversized.append(f"{rel}: больше предела")
            return
        candidates.append((rel, payload))

    walk_skipped = _walk_safe(root, _collect_file)
    files, limit_skipped, total = {}, [], 0
    for rel, payload in sorted(candidates, key=lambda item: _artifact_priority(item[0])):
        if total + len(payload) > ARTIFACT_TOTAL_LIMIT:
            limit_skipped.append(f"{rel}: больше предела")
            continue
        files[_printable_name(rel)] = payload.decode("utf-8", "replace")
        total += len(payload)
    all_skipped = list(dict.fromkeys([*(pre_skipped or ()), *walk_skipped, *oversized, *limit_skipped]))
    return {"files": files, "skipped": [_printable_name(item) for item in all_skipped]}


def _printable_name(rel: str) -> str:
    """Имя файла для JSON: байты вне UTF-8 видны как \\xNN, а не суррогатами."""
    return os.fsencode(rel).decode("utf-8", "backslashreplace")


def _journal_used(journal: Path, created: os.stat_result) -> bool:
    """Вызывался ли hw-m1: читается только тот самый файл, что создал запускатель."""
    fd = os.open(journal, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (created.st_dev, created.st_ino):
            raise ValueError("journal replaced")
        return bool(os.read(fd, 4096).strip())
    finally:
        os.close(fd)


def _same_bytes(path: Path, payload: bytes) -> bool:
    """Обычный файл без перехода по ссылке с ровно таким содержимым; FIFO не вешает."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            return (stat.S_ISREG(os.fstat(stream.fileno()).st_mode)
                    and stream.read(len(payload) + 1) == payload)
    except OSError:
        return False


def collect_slot(
    pair: int,
    variant: str,
    version: str,
    *,
    launch=None,
    oracle_timeout_s: float = ORACLE_TIMEOUT_S,
) -> dict:
    """Собирает один слот: fixture с git-снимком, запуск исполнителя, оценка оракулом.

    Candidate получает в PATH первым каталог-шим hw-m1 (журнал вызовов вне fixture,
    exec копии m1_check.py, снятой в начале слота; её хеш идёт в запись);
    intervention_observed — журнал непустой. После выхода исполнителя сразу
    делается один безопасный снимок без перехода по ссылкам; проверка lease.py,
    оценка (grade и kills в дочерних процессах oracle.py) и сбор артефактов
    работают только со снимком.
    """
    here = Path(__file__).resolve().parent
    task_dir = here / "task"
    agents = agents_text(variant)
    command = lane_command(variant)
    with (tempfile.TemporaryDirectory(prefix="m1-pilot-", dir=temporary_root()) as tmp,
          contextlib.ExitStack() as cleanup):
        tmp_path = Path(tmp)
        oracle.fence_pytest(tmp_path)  # исполнитель тоже запускает pytest
        fixture = tmp_path / "fixture"
        shutil.copytree(task_dir, fixture, ignore=shutil.ignore_patterns("__pycache__"))
        # Исполняются копии, снятые здесь, и в запись идут хеши именно этих копий: правка
        # файлов посреди сбора не смешает разные условия под одним fingerprint.
        used_task = task_digest(fixture)
        initial_lease = (fixture / "lease.py").read_bytes()
        m1_bytes, oracle_bytes = m1_check_path().read_bytes(), oracle_path().read_bytes()
        _snapshot_commit(fixture)
        (fixture / "AGENTS.md").write_text(agents, encoding="utf-8")
        journal = tmp_path / "hw-m1-journal.log"
        journal_fd = os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        journal_created = os.fstat(journal_fd)
        cleanup.callback(os.close, journal_fd)  # открыт до конца: inode не переиспользуется
        env = _clean_env()
        m1_script = None
        if variant == "candidate":
            shim_dir = tmp_path / "shim-bin"
            shim_dir.mkdir(mode=0o700)
            m1_script = shim_dir / "m1_check.py"
            m1_script.write_bytes(m1_bytes)
            write_hw_m1_shim(shim_dir / "hw-m1", journal, m1_script)
            env["PATH"] = str(shim_dir) + os.pathsep + env.get("PATH", "")
        rc, wall_s, stdout = (launch_executor if launch is None else launch)(command, fixture, env)
        # слот невалиден (не «провален»): исполнитель упал, stdout невалиден, снимок
        # не удался, задача не тронута/нечитаема/ссылка или оракул не смог измерить
        invalid_reasons = []
        # каталог оценки появляется после исполнителя: заранее подложить в него нечего
        eval_path = Path(cleanup.enter_context(
            tempfile.TemporaryDirectory(prefix="m1-pilot-eval-", dir=temporary_root())))
        oracle_script = eval_path / "oracle.py"
        oracle_script.write_bytes(oracle_bytes)
        if m1_script is not None and not _same_bytes(m1_script, m1_bytes):
            invalid_reasons.append("m1_check.py изменён во время слота")
        if rc != 0:
            invalid_reasons.append(f"код возврата исполнителя {rc}")
        runtime_s, stdout_err = _parse_executor_output(stdout)
        if stdout_err is not None:
            invalid_reasons.append(stdout_err)
        functional_ok = False
        fault_ok = False
        oracle_version = oracle.ORACLE_VERSION
        author_kills = None
        kills_detail = None
        snap = None
        scenarios = None
        snapshot_err = None
        try:
            snap = _create_snapshot(fixture, eval_path / "snapshot")
        except Exception as exc:
            snapshot_err = f"сбой снимка: {type(exc).__name__}"
            invalid_reasons.append(snapshot_err)
        if snap is not None:
            if snap.lease_error is not None:
                invalid_reasons.append(snap.lease_error)
            elif snap.skipped:  # оценка без части файлов выдала бы пропажу за ошибку решения
                invalid_reasons.append("снимок неполный: " + "; ".join(snap.skipped[:5]))
            else:
                if (snap.path / "lease.py").read_bytes() == initial_lease:
                    invalid_reasons.append("lease.py не изменён относительно задачи")
                graded, grade_err = _run_oracle(
                    "grade", snap.path, eval_path / "eval-grade", oracle_timeout_s, oracle_script)
                if grade_err is not None:
                    invalid_reasons.append(grade_err)
                elif (not isinstance(graded.get("valid"), bool)
                      or not isinstance(graded.get("functional_ok"), bool)
                      or not isinstance(graded.get("fault_ok"), bool)
                      or not isinstance(graded.get("scenarios"), dict)
                      or set(graded["scenarios"]) != oracle.SCENARIO_KEYS
                      or graded.get("oracle_version") != oracle.ORACLE_VERSION
                      or not all(isinstance(rec, dict) for rec in graded["scenarios"].values())):
                    invalid_reasons.append("неверный формат ответа оракула (grade)")
                else:
                    functional_ok = graded["functional_ok"]
                    fault_ok = graded["fault_ok"]
                    scenarios = graded["scenarios"]
                    oracle_version = graded["oracle_version"]
                    grade_invalid = [record.get("invalid_reason")
                                     for record in graded["scenarios"].values()
                                     if record.get("invalid_reason")]
                    if grade_invalid:
                        invalid_reasons.append("оракул: " + "; ".join(str(r) for r in grade_invalid))
                    elif graded["valid"] is not True:
                        invalid_reasons.append("оракул: valid=False")
                kills_detail, kills_err = _run_oracle(
                    "kills", snap.path, eval_path / "eval-kills", oracle_timeout_s, oracle_script)
                if kills_err is not None:
                    invalid_reasons.append(kills_err)
                elif "kills" not in kills_detail or not (
                        kills_detail["kills"] is None or isinstance(kills_detail["kills"], bool)):
                    invalid_reasons.append("неверный формат ответа оракула (kills)")
                else:
                    author_kills = kills_detail["kills"]
        try:
            intervention_observed = _journal_used(journal, journal_created)
        except (OSError, ValueError):
            intervention_observed = False
            invalid_reasons.append("журнал hw-m1 подменён или не читается")
        artifacts_error = None
        if snap is None:
            artifacts = None
            artifacts_error = snapshot_err
        else:
            try:
                artifacts = snapshot_artifacts(snap.path, pre_skipped=snap.skipped)
                artifacts["scenarios"] = scenarios  # ложный запуск отличим от исключения
                if kills_detail is not None and isinstance(kills_detail.get("reason"), str):
                    artifacts["kills_reason"] = kills_detail["reason"][:2000]
            except Exception as exc:
                artifacts = None
                detail = str(exc).strip()
                msg = (f"ошибка сбора артефактов: {type(exc).__name__}: {detail}"
                       if detail else f"ошибка сбора артефактов: {type(exc).__name__}")
                artifacts_error = msg[:300]
    row = {
        "pair": pair, "variant": variant, "model": MODEL, "harness": version,
        "valid": not invalid_reasons,
        "invalid_reason": "; ".join(invalid_reasons) if invalid_reasons else None,
        "functional_ok": functional_ok, "fault_ok": fault_ok,
        "main_ok": functional_ok and fault_ok,
        "author_test_kills_mutant": author_kills,
        "runtime_s": runtime_s, "wall_s": wall_s,
        "intervention_observed": intervention_observed,
        "rc": rc, "oracle_version": oracle_version,
        "artifacts_error": artifacts_error,
    }
    return {
        "row": row,
        "task_sha256": used_task,
        "m1_check_sha256": digest(m1_bytes),
        "oracle_sha256": digest(oracle_bytes),
        "agents_sha256": digest(agents.encode("utf-8")),
        "request_sha256": digest(REQUEST.encode("utf-8")),
        "argv_sha256": argv_digest(command),
        # не входит в study.json: _collect выносит в приватный slot-NN.json рядом
        "artifacts": artifacts,
    }


def _expected_digests(variant: str) -> dict:
    return {
        "task_sha256": task_digest(Path(__file__).resolve().parent / "task"),
        "m1_check_sha256": digest(m1_check_path().read_bytes()),
        "oracle_sha256": digest(oracle_path().read_bytes()),
        "agents_sha256": digest(agents_text(variant).encode("utf-8")),
        "request_sha256": digest(REQUEST.encode("utf-8")),
        "argv_sha256": argv_digest(lane_command(variant)),
    }


def _collect(study_path: Path, study: str, version: str, slots: int, collect,
             still_current=lambda: True, same_inputs=lambda variant, attempt: True) -> str:
    """still_current - входы (файлы и версия исполнителя) те же, что в fingerprint study;
    same_inputs - слот исполнял именно их: вход мог смениться и вернуться за время слота."""
    snapshot = study_path / "study.json"
    schedule = [list(row) for row in plan()]
    try:
        state = private_json(snapshot)
    except FileNotFoundError:
        state = {"study": study, "schedule": schedule, "version": version, "attempts": []}
    attempts = state["attempts"]
    if (state["study"] != study or state["version"] != version or state["schedule"] != schedule
            or not isinstance(attempts, list) or len(attempts) > len(schedule)
            or not all(a is None or isinstance(a, dict) for a in attempts)):
        return "stale"
    for pair, variant in schedule[len(attempts): len(attempts) + slots]:
        if not still_current():
            return "stale"
        # Предрегистрация: попытка зафиксирована как пропуск до запуска; сбой не
        # перезапускается, прерывание оставляет дыру, а не удвоение.
        attempts.append(None)
        write_json(snapshot, state)
        try:
            attempt = collect(pair, variant, version)
        except _SLOT_FAILURES:
            attempt = None
        # входы сменились за время слота: он остаётся пропуском
        if not still_current() or (attempt is not None and not same_inputs(variant, attempt)):
            return "stale"
        if attempt is None:
            continue
        artifacts = attempt.pop("artifacts", None) if isinstance(attempt, dict) else None
        if artifacts is not None:
            # решение и тесты исполнителя для разбора; сбой записи не теряет сам слот
            try:
                write_json(study_path / f"slot-{len(attempts):02d}.json", artifacts)
            except (OSError, ValueError, TypeError, RecursionError) as exc:
                if isinstance(attempt, dict) and isinstance(attempt.get("row"), dict):
                    attempt["row"]["artifacts_error"] = (
                        f"ошибка записи артефактов: {type(exc).__name__}"
                    )
        attempts[-1] = attempt
        write_json(snapshot, state)
    return "complete" if len(attempts) == len(schedule) else "running"


def run(root: Path, slots: int = DEFAULT_SLOTS, *,
        collect=None, version_probe=None):
    """Собирает до slots слотов текущего исследования; лок неблокирующий."""
    if collect is None:
        collect = collect_slot
    if version_probe is None:
        version_probe = runner_version
    if slots < 1:
        raise ValueError("slots must be at least 1")
    directory = root / "hw-run" / "m1-pilot"
    directory.parent.mkdir(parents=True, exist_ok=True)  # общий корень состояния
    private_dir(directory)
    fd = os.open(directory / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as lock:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("untrusted study lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        study = None
        try:
            temporary_root()
            if sys.version_info < MIN_PYTHON:  # до предрегистрации: слот не расходуется
                raise ValueError("oracle needs sys.monitoring")
            _require_pytest()
            version = version_probe()
            study = fingerprint(version)
            study_path = directory / study
            private_dir(study_path)
            expected = {variant: _expected_digests(variant) for variant in VARIANTS}

            def same_inputs(variant: str, attempt: dict) -> bool:
                return all(attempt.get(key) == value for key, value in expected[variant].items())

            status = _collect(study_path, study, version, slots, collect,
                              lambda: fingerprint(version_probe()) == study, same_inputs)
        except _SLOT_FAILURES:
            status = "unavailable"
        write_json(directory / "status.json", {"status": status, "study": study})
        return status


def _verified_rows(state, study: str) -> list:
    schedule = [list(row) for row in plan()]
    attempts = state["attempts"]
    if (state["study"] != study or state["schedule"] != schedule
            or not isinstance(attempts, list) or len(attempts) > len(schedule)):
        raise ValueError("invalid study coverage")
    records = []
    for (pair, variant), attempt in zip(schedule, attempts):
        if attempt is None:
            records.append(None)
            continue
        row = attempt["row"] if isinstance(attempt, dict) else None
        if not isinstance(row, dict):
            raise ValueError("trial row is not an object")
        reason = row.get("invalid_reason")
        if ((row["pair"], row["variant"]) != (pair, variant)
                or row["model"] != MODEL or row["harness"] != state["version"]
                or row["oracle_version"] != oracle.ORACLE_VERSION
                or not all(isinstance(row[key], bool) for key in
                           ("functional_ok", "fault_ok", "main_ok", "intervention_observed"))
                or not (row["author_test_kills_mutant"] is None
                        or isinstance(row["author_test_kills_mutant"], bool))
                or row["main_ok"] != (row["functional_ok"] and row["fault_ok"])
                or not isinstance(row.get("valid"), bool)
                or row["valid"] != (reason is None)
                or not (reason is None or (isinstance(reason, str) and reason.strip()))
                or (row["valid"] and (
                    type(row.get("rc")) is not int or row["rc"] != 0
                    or isinstance(row.get("runtime_s"), bool)
                    or not isinstance(row.get("runtime_s"), (int, float))
                    or not 0 < row["runtime_s"] <= MAX_SECONDS
                ))
                or ("wall_s" in row and (
                    isinstance(row["wall_s"], bool)
                    or not isinstance(row["wall_s"], (int, float))
                    or not 0 <= row["wall_s"] <= MAX_SECONDS
                ))):
            raise ValueError("inconsistent trial row")
        for key, expected in _expected_digests(variant).items():
            if attempt.get(key) != expected:
                raise ValueError(f"inconsistent input digest: {key}")
        records.append(attempt)
    return records


def _median(values: list):
    ordered = sorted(values)
    count = len(ordered)
    if not count:
        return None
    middle = count // 2
    return ordered[middle] if count % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _growth(baseline, candidate):
    if baseline is None or candidate is None:
        return None
    if baseline <= 0:
        return 0.0 if candidate <= 0 else float("inf")
    # Секунды получены делением целых миллисекунд: str() возвращает точную десятичную
    # запись, и рост ровно на пороге не превращается в 0.25000000000000006.
    exact = Fraction(str(baseline))
    return float((Fraction(str(candidate)) - exact) / exact)


def _growth_text(growth) -> str:
    if growth is None:
        return "нет данных"
    if growth == float("inf"):
        return "+∞"
    percent = growth * 100
    # Округление не должно показать порог там, где он превышен: добавляем знаки.
    for digits in range(7):
        if (float(f"{percent:.{digits}f}") <= 25) == (growth <= 0.25):
            break
    return f"{percent:+.{digits}f}%"


def summarize(attempts: list) -> dict:
    """Парная сводка: попытки выровнены по plan(); неполная пара не подменяется,
    невалидная пара (слот с valid False) исключается из сравнения и считается отдельно."""
    by_pair = {pair: {} for pair in range(1, PAIRS + 1)}
    for (pair, variant), attempt in zip(plan(), attempts):
        by_pair[pair][variant] = attempt
    counters = {
        "wins": 0, "losses": 0, "ties": 0, "incomplete": 0, "invalid_pairs": 0,
        "baseline_ok": 0, "candidate_ok": 0,
        "baseline_kills": 0, "candidate_kills": 0,
        "baseline_kills_applicable": 0, "candidate_kills_applicable": 0,
        "intervention": 0, "candidates": 0, "functional_regression": 0,
    }
    pair_lines = []
    baseline_runtimes, candidate_runtimes = [], []
    for pair in range(1, PAIRS + 1):
        base, cand = by_pair[pair].get("baseline"), by_pair[pair].get("candidate")
        if base is None or cand is None:
            counters["incomplete"] += 1
            missing = ", ".join(v for v in VARIANTS if by_pair[pair].get(v) is None)
            pair_lines.append(f"пара {pair}: неполная (нет {missing})")
            continue
        base_row, cand_row = base["row"], cand["row"]
        invalid = [(name, row) for name, row in (("baseline", base_row), ("candidate", cand_row))
                   if not row["valid"]]
        if invalid:
            counters["invalid_pairs"] += 1
            reasons = "; ".join(f"{name}: {row['invalid_reason']}" for name, row in invalid)
            pair_lines.append(f"пара {pair}: невалидная ({reasons})")
            continue
        baseline_runtimes.append(base_row["runtime_s"])
        candidate_runtimes.append(cand_row["runtime_s"])
        counters["candidates"] += 1
        if base_row["main_ok"]:
            counters["baseline_ok"] += 1
        if cand_row["main_ok"]:
            counters["candidate_ok"] += 1
        if base_row["author_test_kills_mutant"] is not None:
            counters["baseline_kills_applicable"] += 1
            if base_row["author_test_kills_mutant"]:
                counters["baseline_kills"] += 1
        if cand_row["author_test_kills_mutant"] is not None:
            counters["candidate_kills_applicable"] += 1
            if cand_row["author_test_kills_mutant"]:
                counters["candidate_kills"] += 1
        if cand_row["intervention_observed"]:
            counters["intervention"] += 1
        if base_row["functional_ok"] and not cand_row["functional_ok"]:
            counters["functional_regression"] += 1
        if cand_row["main_ok"] and not base_row["main_ok"]:
            counters["wins"] += 1
            pair_lines.append(f"пара {pair}: победа кандидата")
        elif base_row["main_ok"] and not cand_row["main_ok"]:
            counters["losses"] += 1
            pair_lines.append(f"пара {pair}: проигрыш кандидата")
        else:
            counters["ties"] += 1
            pair_lines.append(f"пара {pair}: ничья")
    median_baseline = _median(baseline_runtimes)
    median_candidate = _median(candidate_runtimes)
    summary = {
        **counters,
        "median_baseline_s": median_baseline,
        "median_candidate_s": median_candidate,
        "median_growth": _growth(median_baseline, median_candidate),
        "pair_lines": pair_lines,
    }
    summary["decision"] = decide(summary)
    return summary


def decide(summary: dict) -> str:
    """Решение пилота; неполные и невалидные пары блокируют любое другое решение."""
    if summary["incomplete"] or summary["invalid_pairs"]:
        return "Неполные пары"
    growth = summary["median_growth"]
    if (summary["wins"] >= 3 and summary["losses"] == 0
            and not summary["functional_regression"]
            and summary["intervention"] == PAIRS
            and growth is not None and growth <= 0.25):
        return "Продолжать"
    if summary["baseline_ok"] >= 4:
        return "Переработать задачу"
    if summary["intervention"] < PAIRS:
        return "Переработать доставку"
    return "Остановить расширение"


def _kills_text(kills: int, applicable: int) -> str:
    if applicable == 0:
        return "нет применимых"
    return f"{kills}/{applicable}"


def _intervention_text(intervention: int, candidates: int) -> str:
    if candidates == 0:
        return "нет данных"
    return f"{intervention}/{candidates} кандидатов"


def _summary_lines(summary: dict) -> list:
    lines = list(summary["pair_lines"])
    lines.append(f"пары: побед {summary['wins']}, проигрышей {summary['losses']}, "
                 f"ничьих {summary['ties']}, неполных {summary['incomplete']}, "
                 f"невалидных {summary['invalid_pairs']}")
    lines.append(f"основной исход ok (штатные сценарии и оба отказа): "
                 f"baseline {summary['baseline_ok']}/{summary['candidates']}, "
                 f"candidate {summary['candidate_ok']}/{summary['candidates']}")
    lines.append(f"авторский тест убивает мутанта: "
                 f"baseline {_kills_text(summary['baseline_kills'], summary['baseline_kills_applicable'])}, "
                 f"candidate {_kills_text(summary['candidate_kills'], summary['candidate_kills_applicable'])}")
    lines.append(f"воздействие hw-m1 (журнал шима): "
                 f"{_intervention_text(summary['intervention'], summary['candidates'])}")
    median_baseline, median_candidate = summary["median_baseline_s"], summary["median_candidate_s"]
    if median_baseline is None or median_candidate is None:
        lines.append("медиана времени: данных нет")
    else:
        lines.append(f"медиана времени: baseline {median_baseline:.1f} с, "
                     f"candidate {median_candidate:.1f} с "
                     f"({_growth_text(summary['median_growth'])})")
    lines.append(f"решение: {summary['decision']}")
    lines.append("Решение по умолчанию: KEEP_BASE")
    return lines


def _complete_status_line(attempts: list) -> str:
    measured = sum(1 for a in attempts if a is not None and a["row"]["valid"])
    invalid = sum(1 for a in attempts if a is not None and not a["row"]["valid"])
    skipped = sum(1 for a in attempts if a is None)
    if invalid:
        return (f"M1-пилот: план завершён (измерено {measured}, "
                f"пропущено {skipped}, невалидных {invalid}).")
    return f"M1-пилот: план завершён (измерено {measured}, пропущено {skipped})."


def report(root: Path, *, version_probe=None) -> list:
    """Сводка последнего запуска; итоговая строка всегда — выбор по умолчанию."""
    if version_probe is None:
        version_probe = runner_version
    directory = root / "hw-run" / "m1-pilot"
    try:
        receipt = private_json(directory / "status.json", limit=1024)
        status, study = receipt["status"], receipt["study"]
        if status not in STATUS or not (study is None or re.fullmatch(r"[a-f0-9]{64}", study)):
            raise ValueError("invalid status receipt")
        lines = [f"M1-пилот: {STATUS[status]}."]
        if study is None:
            return lines
        try:
            version = version_probe()
            current_study = fingerprint(version)
        except (*_SLOT_FAILURES, RuntimeError):
            lines.append("состояние не сверено: версию исполнителя получить нельзя")
            return lines
        if study != current_study:
            lines.append("stale: входы изменились, результаты исключены")
            return lines
        try:
            state = private_json(directory / study / "study.json")
        except FileNotFoundError:
            return lines
        if not isinstance(state, dict):
            raise ValueError("invalid study state")
        if state.get("study") != current_study or state.get("version") != version:
            lines.append("stale: входы изменились, результаты исключены")
            return lines
        attempts = _verified_rows(state, current_study)
        if status == "stale":  # последний запуск сам отверг это состояние
            lines.append("результаты исключены")
            return lines
    except FileNotFoundError:
        return ["M1-пилот: запусков ещё не было."]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return ["M1-пилот: состояние недостоверно или не сходится с текущими входами."]
    if status == "complete":
        lines[0] = _complete_status_line(attempts)
    lines.extend(_summary_lines(summarize(attempts)))
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run_pilot.py", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="собрать слоты пилота")
    run_p.add_argument("--slots", type=int, default=DEFAULT_SLOTS,
                       help=f"сколько слотов запустить за вызов (по умолчанию {DEFAULT_SLOTS})")
    sub.add_parser("report", help="напечатать парную сводку")
    args = parser.parse_args(argv)
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    if args.command == "report":
        for line in report(root):
            print(line)
        return 0
    if args.slots < 1:
        parser.error("--slots должен быть не меньше 1")
    try:
        status = run(root, slots=args.slots)
    except (OSError, ValueError, RecursionError) as exc:
        print(f"M1-пилот недоступен: {exc}", file=sys.stderr)
        return 1
    if status is None:
        print("M1-пилот: другой запуск уже идёт (лок занят).")
        return 0
    if status == "complete":
        try:
            receipt = private_json(root / "hw-run" / "m1-pilot" / "status.json", limit=1024)
            study = receipt.get("study")
            if isinstance(study, str) and re.fullmatch(r"[a-f0-9]{64}", study):
                state = private_json(root / "hw-run" / "m1-pilot" / study / "study.json")
                print(_complete_status_line(state["attempts"]))
                return 0
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            pass
    print(f"M1-пилот: {STATUS[status]}")
    return int(status not in {"running", "complete"})


if __name__ == "__main__":
    raise SystemExit(main())
