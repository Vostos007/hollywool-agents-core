"""hw_prune: свёртка и удаление старых записей заданий hw-run.

Каталог заданий jobs_root() растёт без предела: почти весь объём — stdout.txt
завершённых заданий. Две ступени, обе по возрасту записи (время самого свежего
файла внутри записи, не mtime папки):

- свёртка (compact_days, по умолчанию 7): у завершённого задания удаляются
  stdout.txt и scratch; stderr.txt остаётся — он маленький, а классификатор
  hw_run_classify берёт из него признаки лимита и срок сброса; result.json,
  status.json, request.json, command.json остаются. stdout_output_tokens
  свёрнутой записи даёт (None, False): счётчик токенов выставляется сразу
  после задания, а срок свёртки больше этого окна;
- удаление (retention_days, по умолчанию 30): запись целиком.

Безопасность прохода — fail closed: при любой ошибке или сомнении запись не
трогается.

- Корень открывается os.open(O_DIRECTORY|O_NOFOLLOW): корень-симлинк отменяет
  проход. Каждая запись открывается относительно fd корня и сверяется по
  (st_dev, st_ino) с тем, что видели при обходе; подменённое имя не удаляется.
  Удаление выполняется после перемещения и повторной сверки inode в карантине.
- Общий замок задач (tasks_lock) держится только на время составления списка
  кандидатов: имена и lstat, без чтения содержимого. Дальше каждая запись
  обрабатывается под собственным .lock: flock LOCK_EX|LOCK_NB на дескрипторе,
  открытом с O_NOFOLLOW|O_NONBLOCK, fstat требует обычный файл. Занятый замок,
  FIFO, симлинк или каталог на месте .lock делают запись «неизвестной» — она
  пропускается, проход не зависает.
- Бюджет прохода (PRUNE_BUDGET_S) проверяется и внутри обхода одной записи
  (подсчёт свежего mtime); не уложилась — остаток переносится на следующий
  проход, запись в этот раз не трогается.
- request.json, result.json, status.json и attempts.json читаются как
  недоверенные: обычный файл, O_NOFOLLOW, лимит размера, ловятся ValueError и
  RecursionError, runner_pid — только int > 0. Любая ошибка чтения
  _diffs/*/attempts.json отменяет и удаление, и свёртку во всём проходе.
- Незавершённые записи не трогаются. Защита worktree проверяется для всех
  записей до любого решения, включая записи только с request.json; worktree
  жив, только если .git — обычный файл с первой строкой «gitdir: <путь>» и
  путь существует. workdir, который не удалось прочитать, запрещает удаление
  (свёртка возможна).

Что не трогается: _diffs целиком и задание из _diffs/*/attempts.json (latest),
_workspace, любые имена кроме job-* формата SAFE_ID. Симлинки не проходят:
ссылки внутри записи снимаются unlink, цель не затрагивается, запись-симлинк
пропускается.

Запуск: при старте `hw-run task` (не чаще раза в сутки, отметка в state_dir),
в ночном цикле hw_night.py (без суточной отметки) и вручную
`hw-run prune [--dry-run]`. Суточная отметка читается и пишется через
O_NOFOLLOW с лимитом размера (запись — mkstemp + os.replace) и перепроверяется
уже под tasks_lock: если другой процесс прошёл сегодня — проход не выполняется.

Конфиг — необязательный $XDG_CONFIG_HOME/hw-run/jobs.json: compact_days,
retention_days; только конечные числа, значения зажимаются в CLAMPS, битый
конфиг — значения по умолчанию (тот же приём, что events.json у hw_events).

Лог: одна строка в stderr — сколько свёрнуто, удалено и байт освобождено;
содержимое вывода заданий туда не попадает.
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import json
import math
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

import hw_run  # тот же каталог; hw_run импортирует этот модуль лениво, цикла нет

DEFAULTS = {
    "compact_days": 7,     # старше — свёртка: stdout.txt, scratch
    "retention_days": 30,  # старше — запись удаляется целиком
}
CLAMPS = {
    "compact_days": (1, 365),
    "retention_days": (1, 730),
}
PRUNE_BUDGET_S = 10.0   # потолок одного прохода; остаток — в следующий раз
DAY_S = 86400
_COMPACT_FILES = ("stdout.txt",)
_PROTECTED_NAMES = frozenset({"_diffs", "_workspace"})
_MARKER_NAME = "prune_daily.mark"
_JSON_LIMIT = 1 << 20   # недоверенный JSON записи: не больше 1 МБ
_MARKER_LIMIT = 64
_PID_MAX = 1 << 22      # потолок /proc/sys/kernel/pid_max; больше — не наш pid


class _Unreadable(OSError):
    """Файл записи не прочитан безопасно: не обычный файл или больше лимита."""


class _BudgetExhausted(Exception):
    """Дедлайн прохода истёк внутри обработки записи: запись не трогается."""


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path(os.environ.get("HOME") or Path.home()) / ".config"
    return Path(base) / "hw-run" / "jobs.json"


def load_config() -> dict:
    """Значения из jobs.json зажимаются в границы CLAMPS; не число, NaN или
    бесконечность — по умолчанию. Тот же приём, что hw_events.load_config."""
    cfg = dict(DEFAULTS)
    try:
        data = json.loads(_read_plain(str(config_path()), 65536).decode("utf-8"))
    except (OSError, ValueError, RecursionError, OverflowError):
        return cfg
    if not isinstance(data, dict):
        return cfg
    for key, (low, high) in CLAMPS.items():
        value = data.get(key, DEFAULTS[key])
        try:
            finite = math.isfinite(value) if isinstance(value, (int, float)) else False
        except OverflowError:
            return dict(DEFAULTS)
        if isinstance(value, bool) or not finite:
            value = DEFAULTS[key]
        cfg[key] = int(min(max(int(value), low), high))
    return cfg


# --- чтение записи без записи в неё ---------------------------------------------------------------


def _lstat_at(dir_fd: int, name: str):
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return None


def _is_regular_at(dir_fd: int, name: str) -> bool:
    st = _lstat_at(dir_fd, name)
    return st is not None and stat.S_ISREG(st.st_mode)


def _read_fd_limited(fd: int, limit: int) -> bytes:
    """Содержимое с уже открытого дескриптора: обычный файл, не больше limit байт."""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise _Unreadable("not a regular file")
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        chunk = os.read(fd, min(65536, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > limit:
        raise _Unreadable("too big")
    return b"".join(chunks)


def _read_file_at(dir_fd: int, name: str, limit: int) -> bytes:
    """Обычный файл по имени относительно fd: O_NOFOLLOW|O_NONBLOCK, лимит размера.
    Отсутствует — FileNotFoundError; другое отклонение — _Unreadable."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        return _read_fd_limited(fd, limit)
    finally:
        os.close(fd)


def _read_plain(path: str, limit: int) -> bytes:
    """То же по абсолютному пути (суточная отметка, .git worktree)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        return _read_fd_limited(fd, limit)
    finally:
        os.close(fd)


def _read_json_at(dir_fd: int, name: str, limit: int = _JSON_LIMIT):
    """Недоверенный JSON записи. Отсутствует — FileNotFoundError; любое другое
    отклонение (симлинк, не обычный файл, больше лимита, битый JSON, слишком
    глубокая вложенность) — None: вызывающий не трогает запись."""
    try:
        data = _read_file_at(dir_fd, name, limit)
    except _Unreadable:
        return None
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return None


def _runner_pid_ok(status: dict) -> bool:
    """runner_pid, если он есть, — только int в диапазоне pid; иначе статус не
    доверенный: запись «неизвестно», не трогать."""
    runner = status.get("runner_pid")
    if runner is None:
        return True
    return type(runner) is int and 0 < runner <= _PID_MAX


def _finished(job_fd: int) -> bool:
    """Завершено = result.json — обычный файл, а раннер из status.json не жив.
    Только чтение: ни _job_status (пишет status.json и убивает группы), ни
    сигналов. Битый или недоверенный статус — «неизвестно»: не завершено."""
    try:
        status = _read_json_at(job_fd, "status.json")
    except FileNotFoundError:
        return False
    if not isinstance(status, dict) or not _runner_pid_ok(status):
        return False
    if status.get("survivors_unverified"):
        return False  # потерянное задание с непроверенными процессами: папка ещё занята
    runner = status.get("runner_pid")
    if runner is not None and hw_run.process_alive(
            runner, status.get("runner_start"), alive=hw_run.pid_alive, ticks=hw_run.start_ticks):
        return False
    st = _lstat_at(job_fd, "result.json")
    return st is not None and stat.S_ISREG(st.st_mode)


def _workdir_and_trusted(job_fd: int) -> tuple[str | None, bool]:
    """workdir записи: из request.json, иначе из result.json. Второе значение —
    доверие: False, когда существует хотя бы один из файлов, но прочитать его
    или его workdir не удалось (fail closed: запись не удаляется, свёртка
    возможна). Отсутствие workdir также запрещает удаление."""
    workdir: str | None = None
    trusted = True
    for name in ("request.json", "result.json"):
        try:
            st = os.stat(name, dir_fd=job_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            trusted = False
            continue
        if not stat.S_ISREG(st.st_mode):
            trusted = False
            continue
        data = _read_json_at(job_fd, name)
        if not isinstance(data, dict):
            trusted = False
            continue
        value = data.get("workdir")
        if value is None:
            continue
        if isinstance(value, str) and value:
            if workdir is None:
                workdir = value
        else:
            trusted = False  # workdir неожиданной формы: отсутствие защиты не доказано
    return workdir, trusted and workdir is not None


def _is_live_worktree(workdir: str) -> bool:
    """Живой связанный git worktree: .git — обычный файл, его первая строка —
    «gitdir: <путь>», и путь существует. Обычный репозиторий (.git — папка) и
    битая ссылка защиты не дают. Проверяются и путь как записан, и путь с
    раскрытыми симлинками (workdir может быть ссылкой на подпапку worktree):
    живой по любому — защищён. Только чтение, запись не ведётся."""
    if not workdir:
        return True
    try:
        resolved = os.path.realpath(workdir)
    except (OSError, ValueError):
        return True
    paths = {os.path.abspath(workdir), resolved}
    return any(_is_live_worktree_at(path) for path in paths)


def _is_live_worktree_at(start: str) -> bool:
    current = start
    while True:
        git = os.path.join(current, ".git")
        try:
            st = os.lstat(git)
        except FileNotFoundError:
            try:
                if not stat.S_ISDIR(os.stat(current).st_mode):
                    return True
            except FileNotFoundError:
                # папки уже нет: защитить запись может только живой worktree выше по пути
                pass
            except OSError:
                return True
            parent = os.path.dirname(current)
            if parent == current:
                return False
            current = parent
            continue
        except OSError:
            return True
        if stat.S_ISDIR(st.st_mode):
            return False
        try:
            data = _read_plain(git, 512)
        except OSError:
            return True
        break
    lines = data.decode("utf-8", errors="replace").splitlines()
    if not lines:
        return False
    first = lines[0].strip()
    if not first.startswith("gitdir:"):
        return False
    target = first[len("gitdir:"):].strip()
    if not target:
        return False
    if not os.path.isabs(target):
        target = os.path.join(current, target)
    try:
        os.stat(target)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _diffs_protected(root_fd: int, deadline: float | None = None) -> tuple[set[str], bool]:
    """Имена заданий из _diffs/*/attempts.json (latest): приёмка ждёт свой результат
    в этой записи (hw_accept._publish). Только чтение; _diffs целиком не трогается.
    Отсутствие attempts.json — слот без попыток, не ошибка; любая ошибка чтения
    существующего индекса — (set(), False): проход ничего не удаляет и не сворачивает."""
    protected: set[str] = set()
    try:
        diffs_fd = os.open("_diffs", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                           dir_fd=root_fd)
    except FileNotFoundError:
        return protected, True
    except OSError:
        return protected, False
    try:
        try:
            with os.scandir(diffs_fd) as scan:
                slots = []
                for entry in scan:
                    if deadline is not None and time.monotonic() > deadline:
                        return set(), False  # бюджет исчерпан: проход отменяется
                    slots.append(entry.name)
        except OSError:
            return protected, False
        for slot in slots:
            if deadline is not None and time.monotonic() > deadline:
                return set(), False
            try:
                slot_fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                  dir_fd=diffs_fd)
            except FileNotFoundError:
                continue
            except OSError:
                return protected, False
            try:
                order = _read_json_at(slot_fd, "attempts.json")
            except FileNotFoundError:
                continue
            finally:
                os.close(slot_fd)
            if (not isinstance(order, dict) or set(order) != {"seq", "latest"}
                    or type(order["seq"]) is not int or order["seq"] < 1
                    or not isinstance(order["latest"], str)
                    or not order["latest"].startswith("job-")
                    or not hw_run.SAFE_ID_RE.fullmatch(order["latest"])):
                return protected, False
            protected.add(order["latest"])
        if deadline is not None and time.monotonic() > deadline:
            return set(), False  # время вышло во время чтения последнего слота
        return protected, True
    finally:
        os.close(diffs_fd)


# --- обход дерева записи через fd -----------------------------------------------------------------


def _budget_check(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise _BudgetExhausted


def _walk_fd(top_fd: int, deadline: float, see) -> None:
    """Один проход по дереву записи через fd: каталоги открываются с O_NOFOLLOW
    и сверяются по (dev, ino) с тем, что видели при скане; симлинк считается
    файлом, внутрь не идём. Превышен дедлайн — _BudgetExhausted; каталог не
    читается — _Unreadable. Для вызывающего оба означают fail closed."""
    stack: list[tuple[int, bool]] = [(top_fd, False)]
    try:
        while stack:
            cur_fd, owned = stack.pop()
            try:
                try:
                    with os.scandir(cur_fd) as scan:
                        entries = []
                        for entry in scan:
                            _budget_check(deadline)
                            entries.append((entry.name, entry.stat(follow_symlinks=False)))
                except OSError as exc:
                    raise _Unreadable(f"scandir failed: {exc}") from exc
                for name, st in entries:
                    _budget_check(deadline)
                    if not stat.S_ISDIR(st.st_mode):
                        see(st)
                        continue
                    try:
                        sub_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                                         | os.O_CLOEXEC, dir_fd=cur_fd)
                    except OSError as exc:
                        # Не открылся (EMFILE, подмена, права): содержимое не проверено —
                        # возраст и размер неизвестны, fail closed.
                        raise _Unreadable(f"open failed: {exc}") from exc
                    try:
                        same = os.path.samestat(os.fstat(sub_fd), st)
                    except OSError:
                        same = False
                    if not same:
                        with contextlib.suppress(OSError):
                            os.close(sub_fd)
                        raise _Unreadable("directory replaced between scan and open")
                    stack.append((sub_fd, True))
            finally:
                if owned:
                    os.close(cur_fd)
    finally:
        while stack:
            fd, owned = stack.pop()
            if owned:
                with contextlib.suppress(OSError):
                    os.close(fd)


def _newest_file_mtime(job_fd: int, deadline: float) -> float | None:
    """Время самого свежего НЕ-каталога внутри записи (по fd: подмена замечена).
    mtime самой папки не считается: свёртка удаляет из неё файлы и освежила бы
    её mtime навсегда. Нет файлов или нечитаемая часть — None: возраст
    неизвестен, не трогать."""
    newest = None

    def see(st: os.stat_result) -> None:
        nonlocal newest
        newest = st.st_mtime if newest is None else max(newest, st.st_mtime)

    try:
        _walk_fd(job_fd, deadline, see)
    except _Unreadable:
        return None
    return newest


def _tree_size_fd(job_fd: int, deadline: float, *, strict: bool = False) -> int:
    """Размер дерева для лога. strict=True: нечитаемая часть поднимает _Unreadable
    (перед удалением: не прочитал целиком — не удаляю)."""
    total = 0

    def see(st: os.stat_result) -> None:
        nonlocal total
        total += st.st_size

    try:
        _walk_fd(job_fd, deadline, see)
    except _Unreadable:
        if strict:
            raise
    return total


# --- собственный замок записи ---------------------------------------------------------------------


@contextlib.contextmanager
def _job_lock(job_fd: int):
    """Собственный .lock записи: flock LOCK_EX|LOCK_NB на дескрипторе, открытом
    с O_NOFOLLOW|O_NONBLOCK; fstat требует обычный файл. Занято, FIFO, симлинк
    или каталог — False: запись «неизвестно», не трогается, проход не виснет.
    Нет файла .lock — некому держать: запись свободна."""
    fd = None
    usable = False
    try:
        fd = os.open(".lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=job_fd)
        usable = True  # пока не проверили fstat и flock
    except FileNotFoundError:
        usable = True  # файла .lock нет — держать запись некому
    except OSError:
        usable = False  # симлинк/FIFO/прочее — «неизвестно»
    if fd is not None and usable:
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    usable = False  # держит раннер или другой проход
            else:
                usable = False
        except OSError:
            usable = False
    try:
        yield usable
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


# --- решение и действие ---------------------------------------------------------------------------


def _consider(job_fd: int, *, now: float, cfg: dict, deadline: float) -> tuple[str, float] | None:
    """('compact' | 'delete', возраст в сутках) или None. Запись уже под своим
    .lock; проверки только чтение, fail closed. Защита worktree проверяется для
    всех записей до любого решения — включая записи без status.json и
    result.json, но с request.json."""
    newest = _newest_file_mtime(job_fd, deadline)
    if newest is None:
        return None
    age_days = max(0.0, (now - newest) / DAY_S)
    for name in ("status.json", "result.json", "request.json"):
        try:
            receipt = os.stat(name, dir_fd=job_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if not stat.S_ISREG(receipt.st_mode):
            return None
    has_status = _is_regular_at(job_fd, "status.json")
    has_result = _is_regular_at(job_fd, "result.json")
    workdir, trusted = _workdir_and_trusted(job_fd)
    if workdir is not None and _is_live_worktree(workdir):
        return None  # живой связанный worktree: запись нужна открытому PR
    gone = workdir is not None and not os.path.exists(workdir)
    if not has_status and not has_result:
        # Запись без квитанций (пустая или только request): тот же замок и та же
        # проверка worktree, что у остальных; нечитаемый workdir запрещает удаление.
        if not trusted or gone:
            return None
        return ("delete", age_days) if age_days >= cfg["retention_days"] else None
    if age_days < cfg["compact_days"]:
        return None
    if not _finished(job_fd):
        return None
    if not trusted or gone:
        # workdir не читается или его уже нет: удалить нельзя, свёртка допустима
        return ("compact", age_days)
    return ("delete" if age_days >= cfg["retention_days"] else "compact", age_days)


def _overlay_expired(job_fd: int, *, now: float, cfg: dict) -> bool:
    """Задание завершено, и его итог старше срока свёртки."""
    if not _is_regular_at(job_fd, "status.json") or not _is_regular_at(job_fd, "result.json"):
        return False
    if not _finished(job_fd):
        return False
    receipt = _lstat_at(job_fd, "result.json")
    return receipt is not None and now - receipt.st_mtime >= cfg["compact_days"] * DAY_S


def _drop_overlay(job_fd: int, deadline: float) -> int:
    """Слои ревью (`overlay`), которые потерянный или отменённый запуск не убрал за
    собой: в записи завершённого задания они не нужны. overlayfs оставляет в них
    каталог без прав `work/work` — без этого шага возраст записи не читается и она
    не чистится никогда. Симлинк снаружи и внутри не раскрывается."""
    st = _lstat_at(job_fd, "overlay")
    if st is None or not stat.S_ISDIR(st.st_mode):
        return 0
    size = 0
    try:
        for _here, dirs, files, dir_fd in os.fwalk("overlay", dir_fd=job_fd):
            for name in dirs + files:
                _budget_check(deadline)
                item = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if not stat.S_ISDIR(item.st_mode):
                    size += item.st_size
                elif item.st_mode & 0o700 != 0o700:
                    os.chmod(name, 0o700, dir_fd=dir_fd)
        shutil.rmtree("overlay", dir_fd=job_fd)
    except OSError:
        return 0
    return size


def _compact_record(job_fd: int, deadline: float) -> int:
    """Свёртка: stdout.txt и scratch уходят, stderr.txt и квитанции остаются.
    Возвращает освобождённые байты; идемпотентно; при подмене — fail closed."""
    freed = 0
    st = _lstat_at(job_fd, "stdout.txt")
    if st is not None and not stat.S_ISDIR(st.st_mode):
        try:
            os.unlink("stdout.txt", dir_fd=job_fd)
        except OSError:
            pass
        else:
            freed += st.st_size
    st = _lstat_at(job_fd, "scratch")
    if st is None:
        return freed
    if stat.S_ISDIR(st.st_mode):
        try:
            scratch_fd = os.open("scratch", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                                 | os.O_CLOEXEC, dir_fd=job_fd)
        except OSError:
            return freed  # заменён симлинком или файлом: каталога здесь нет
        size = 0
        try:
            if not os.path.samestat(os.fstat(scratch_fd), st):
                return freed  # подменён между lstat и открытием
            size = _tree_size_fd(scratch_fd, deadline)
        finally:
            os.close(scratch_fd)
        st_now = _lstat_at(job_fd, "scratch")
        if st_now is None or not os.path.samestat(st_now, st):
            return freed  # имя указывает уже на другой объект: не трогаем
        try:
            shutil.rmtree("scratch", dir_fd=job_fd)
        except OSError:
            return freed
        return freed + size
    try:
        os.unlink("scratch", dir_fd=job_fd)
    except OSError:
        return freed
    return freed + st.st_size


def _delete_record(root_fd: int, name: str, job_fd: int, deadline: float) -> tuple[int, bool]:
    """Переместить запись в карантин и удалить только проверенный inode."""
    st = _lstat_at(root_fd, name)
    if st is None or not os.path.samestat(st, os.fstat(job_fd)):
        return 0, False
    try:
        freed = _tree_size_fd(job_fd, deadline, strict=True)
        _budget_check(deadline)
    except (_BudgetExhausted, _Unreadable):
        return 0, False  # бюджет исчерпан или часть записи не прочиталась: не удаляем
    try:
        try:
            os.mkdir('_prune_trash', 0o700, dir_fd=root_fd)
        except FileExistsError:
            pass
        trash_fd = os.open('_prune_trash', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
    except OSError:
        return 0, False
    try:
        st = os.fstat(trash_fd)
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
            return 0, False
        fcntl.flock(trash_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        dst = f'{name}.{secrets.token_hex(4)}'
        marker = dst + '.expected'
        marker_fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=trash_fd)
        with os.fdopen(marker_fd, 'w') as handle:
            st = os.fstat(job_fd)
            handle.write(f'{st.st_dev} {st.st_ino}')
        os.rename(name, dst, src_dir_fd=root_fd, dst_dir_fd=trash_fd)
        moved_fd = os.open(dst, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=trash_fd)
        try:
            same = os.path.samestat(os.fstat(moved_fd), os.fstat(job_fd))
        finally:
            os.close(moved_fd)
        if not same:
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.renameat2(trash_fd, os.fsencode(dst), root_fd, os.fsencode(name), 1) != 0:
                os.rename(dst, 'hold-' + dst, src_dir_fd=trash_fd, dst_dir_fd=trash_fd)
                print(f'hw-run prune: оставлено в карантине hold-{dst}', file=sys.stderr)
            os.unlink(marker, dir_fd=trash_fd)
            return 0, False
        shutil.rmtree(dst, dir_fd=trash_fd)
        os.unlink(marker, dir_fd=trash_fd)
        return freed, True
    except (OSError, AttributeError):
        return 0, False
    finally:
        os.close(trash_fd)


def _clean_trash(root_fd: int, deadline: float) -> None:
    """Удалять только записи с сохранённым до переименования inode и свободным .lock."""
    try:
        trash_fd = os.open('_prune_trash', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
    except OSError:
        return
    try:
        st = os.fstat(trash_fd)
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
            return
        try:
            fcntl.flock(trash_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        markers = []
        with os.scandir(trash_fd) as scan:
            for entry in scan:
                _budget_check(deadline)
                if entry.name.endswith('.expected'):
                    markers.append(entry.name)
        for marker in markers:
            _budget_check(deadline)
            dst = marker[:-len('.expected')]
            original, separator, suffix = dst.rpartition('.')
            if (not separator or not re.fullmatch(r'[0-9a-f]{8}', suffix)
                    or not original.startswith('job-') or not hw_run.SAFE_ID_RE.fullmatch(original)):
                continue
            try:
                dev, ino = map(int, _read_file_at(trash_fd, marker, 128).split())
                fd = os.open(dst, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=trash_fd)
            except FileNotFoundError:
                with contextlib.suppress(OSError):
                    os.unlink(marker, dir_fd=trash_fd)
                continue
            except (OSError, ValueError):
                continue
            try:
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) != (dev, ino):
                    print(f'hw-run prune: несовпадение в карантине {dst}', file=sys.stderr)
                    continue
                with _job_lock(fd) as locked:
                    if locked and os.path.samestat(os.stat(dst, dir_fd=trash_fd, follow_symlinks=False), st):
                        shutil.rmtree(dst, dir_fd=trash_fd)
                        os.unlink(marker, dir_fd=trash_fd)
            except OSError:
                continue
            finally:
                os.close(fd)
    finally:
        os.close(trash_fd)


def _compact_dry_fd(job_fd: int, deadline: float) -> int:
    """Сколько байт освободит свёртка этой записи, ничего не удаляя."""
    freed = 0
    st = _lstat_at(job_fd, "stdout.txt")
    if st is not None and not stat.S_ISDIR(st.st_mode):
        freed += st.st_size
    st = _lstat_at(job_fd, "scratch")
    if st is None:
        return freed
    if stat.S_ISDIR(st.st_mode):
        try:
            scratch_fd = os.open("scratch", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                                 | os.O_CLOEXEC, dir_fd=job_fd)
        except OSError:
            return freed
        try:
            if os.path.samestat(os.fstat(scratch_fd), st):
                freed += _tree_size_fd(scratch_fd, deadline)
        finally:
            os.close(scratch_fd)
        return freed
    return freed + st.st_size


# --- суточная отметка -----------------------------------------------------------------------------


def _marker_path() -> Path:
    return hw_run.state_dir() / _MARKER_NAME


def _daily_due(now: float) -> bool:
    """Суточная отметка: обычный файл, O_NOFOLLOW|O_NONBLOCK, лимит размера.
    Нет отметки или её не удалось безопасно прочитать — проход назначен."""
    try:
        data = _read_plain(str(_marker_path()), _MARKER_LIMIT)
    except OSError:
        return True
    return data.decode("utf-8", errors="replace").strip() != time.strftime("%Y-%m-%d", time.gmtime(now))


def _mark_daily(now: float) -> bool:
    """Отметка за сегодня: временный файл через mkstemp (O_EXCL, 0600) в
    state_dir, затем os.replace. Сбой — проход остаётся без отметки, ничего
    не ломает."""
    today = time.strftime("%Y-%m-%d", time.gmtime(now)).encode("utf-8")
    try:
        hw_run.owned_unwritable_directory(hw_run.state_dir())
        fd, tmp = tempfile.mkstemp(dir=hw_run.state_dir(), prefix=f"{_MARKER_NAME}.", suffix=".tmp")
    except OSError:
        return False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(today)
        os.replace(tmp, _marker_path())
        return True
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return False


# --- проход чистки --------------------------------------------------------------------------------


def prune_jobs(now: float, *, dry_run: bool = False, daily_gate: bool = False,
               budget_s: float = PRUNE_BUDGET_S, log_always: bool = False) -> dict:
    """Один проход чистки. Не поднимает исключений наружу по обычным сбоям
    каталога: занятый общий замок и нехватка бюджета — штатный пропуск,
    остаток переносится на следующий проход. Любая ошибка — запись не трогается."""
    cfg = load_config()
    stats = {
        "dry_run": bool(dry_run),
        "scanned": 0,
        "compacted": 0,
        "deleted": 0,
        "freed_bytes": 0,
        "compact_days": cfg["compact_days"],
        "retention_days": cfg["retention_days"],
        "busy_tasks_lock": False,
        "daily_skipped": bool(daily_gate and not _daily_due(now)),
        "budget_exhausted": False,
        "pass_cancelled": False,
    }
    if stats["daily_skipped"]:
        return stats
    if not shutil.rmtree.avoids_symlink_attacks:
        return stats  # платформа без защиты rmtree: fail closed, проход не выполняется
    try:
        root_fd = os.open(str(hw_run.jobs_root()),
                          os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return stats
    deadline = time.monotonic() + max(0.0, budget_s)
    try:
        try:
            with hw_run.tasks_lock(wait_s=0.0):
                # Суточная отметка перепроверяется под замком: пока ждали или
                # сканировали, другой процесс мог уже пройти сегодня.
                if daily_gate and not _daily_due(now):
                    stats["daily_skipped"] = True
                    return stats
                if daily_gate and not dry_run and not _mark_daily(now):
                    stats["pass_cancelled"] = True
                    return stats
                # Замок держится только на фазу списка: имена и lstat, без
                # чтения содержимого записей.
                candidates = _candidate_list(root_fd, deadline)
                if candidates is None:
                    stats["pass_cancelled"] = True
                    return stats
        except hw_run.HwRunError:
            stats["busy_tasks_lock"] = True  # занято другим запуском: пропуск без ожидания
            return stats
        except _BudgetExhausted:
            stats["budget_exhausted"] = True
            return stats
        # Общий замок отпущен: дальше каждая запись — под собственным .lock.
        try:
            protected, diffs_ok = _diffs_protected(root_fd, deadline)
        except OSError:
            diffs_ok = False
        if not diffs_ok:
            stats["pass_cancelled"] = True
            return stats
        if not dry_run:
            try:
                _clean_trash(root_fd, deadline)
            except _BudgetExhausted:
                stats["budget_exhausted"] = True
                return stats
            except OSError:
                stats["pass_cancelled"] = True
                return stats
        candidates = [candidate for candidate in candidates if candidate[0] not in protected]
        _process(root_fd, candidates, now=now, cfg=cfg, stats=stats,
                 deadline=deadline, dry_run=dry_run)
    finally:
        os.close(root_fd)
    if not dry_run and (log_always or stats["compacted"] or stats["deleted"]):
        print(f"hw-run prune: свёрнуто {stats['compacted']}, удалено {stats['deleted']}, "
              f"освобождено {stats['freed_bytes']} Б", file=sys.stderr)
    return stats


def _candidate_list(root_fd: int, deadline: float) -> list[tuple[str, int, int]] | None:
    """Кандидаты: имена + (st_dev, st_ino), только lstat, без чтения содержимого.
    None — корень не читается: проход не удаляет и не сворачивает ничего."""
    candidates: list[tuple[str, int, int]] = []
    try:
        with os.scandir(root_fd) as scan:
            for entry in scan:
                _budget_check(deadline)
                name = entry.name
                if not name.startswith("job-") or not hw_run.SAFE_ID_RE.fullmatch(name):
                    continue
                if name in _PROTECTED_NAMES:
                    continue
                st = entry.stat(follow_symlinks=False)
                if not stat.S_ISDIR(st.st_mode):
                    continue  # запись-симлинк или файл — не наша запись
                candidates.append((name, st.st_dev, st.st_ino))
    except OSError:
        return None
    return candidates


def _process(root_fd: int, candidates: list[tuple[str, int, int]], *, now: float, cfg: dict,
             stats: dict, deadline: float, dry_run: bool) -> None:
    """Обработка кандидатов вне tasks_lock: каждая запись под собственным .lock.
    Дедлайн проверяется и между записями, и внутри обхода записи."""
    for name, dev, ino in candidates:
        try:
            _budget_check(deadline)
            _handle_record(root_fd, name, dev, ino, now=now, cfg=cfg, stats=stats,
                           deadline=deadline, dry_run=dry_run)
        except _BudgetExhausted:
            stats["budget_exhausted"] = True
            return


def _handle_record(root_fd: int, name: str, dev: int, ino: int, *, now: float, cfg: dict,
                   stats: dict, deadline: float, dry_run: bool) -> None:
    try:
        job_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                         dir_fd=root_fd)
    except OSError:
        return  # исчезла или заменена симлинком/файлом: это уже не запись из скана
    try:
        st = os.fstat(job_fd)
    except OSError:
        os.close(job_fd)
        return
    if (st.st_dev, st.st_ino) != (dev, ino):
        os.close(job_fd)
        return  # имя указывает на другой объект: fail closed
    stats["scanned"] += 1
    try:
        with _job_lock(job_fd) as locked:
            if not locked:
                return  # замок занят или подозрителен: запись «неизвестно»
            if not dry_run and _overlay_expired(job_fd, now=now, cfg=cfg):
                stats["freed_bytes"] += _drop_overlay(job_fd, deadline)
            decision = _consider(job_fd, now=now, cfg=cfg, deadline=deadline)
            if decision is None:
                return
            action, _age = decision
            if action == "delete":
                if dry_run:
                    stats["deleted"] += 1
                    stats["freed_bytes"] += _tree_size_fd(job_fd, deadline)
                else:
                    freed, gone = _delete_record(root_fd, name, job_fd, deadline)
                    stats["freed_bytes"] += freed
                    if gone:
                        stats["deleted"] += 1
            elif dry_run:
                stats["compacted"] += 1
                stats["freed_bytes"] += _compact_dry_fd(job_fd, deadline)
            else:
                freed = _compact_record(job_fd, deadline)
                stats["freed_bytes"] += freed
                if freed:
                    stats["compacted"] += 1
    finally:
        os.close(job_fd)
