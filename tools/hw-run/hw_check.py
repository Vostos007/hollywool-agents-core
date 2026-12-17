"""hw_check: объявленная проверка после задания-правки hw-run.

Репозиторий может объявить проверки в файле .hw-run/check.json. После задания-
правки с итогом ok ядро hw-run вызывает run(): команды идут по порядку без
оболочки, вывод пишется в журнал задания (потолок 2 МиБ, дальше одна строка-
пометка и отбрасывание; труба при этом дочитывается до конца). Объявление
читается ТОЛЬКО из базового коммита (снимок до запуска исполнителя) — команды
из файла рабочей папки не берутся, а его подмена видна в поле declaration_changed. Сами файлы,
которые запускают объявленные команды, лежат в рабочей папке исполнителя: их
правка (закоммиченная и нет, включая удаление) видна в checkers_changed и
checkers_changed_files. Эталон (текст объявления и хеши файлов проверки)
снимается ДО запуска исполнителя и живёт только в памяти hw-run; после
исполнителя git его рабочей папки эталоном не служит, сверка идёт прямым
чтением файлов и до запуска первой команды.
Правка тестов и вспомогательных файлов, которые проверка читает сама, и новый
файл в объявленном каталоге не видны — это ловит только независимая проверка.
Итог возвращается словарём со
статусом none|invalid|green|red|timeout|cancelled|error; исход задания эта
проверка не меняет никогда — её итог hw_run кладёт в result.json["check"].

Модуль не импортирует hw_run (круговой импорт): чистка секретов приходит из
hw_events.scrub_secrets, чтение трубы и убийство группы — стандартной
библиотекой. Ошибка программиста поднимается наружу (её ловит hw_run); сбой
ввода-вывода журнала и другие OSError превращаются в итог error, задание не
ломают.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import posixpath
import re
import select
import signal
import stat
import subprocess
import time
from pathlib import Path

import hw_events

DECL_PATH = ".hw-run/check.json"
MAX_DECL_BYTES = 16 * 1024          # объявление длиннее — invalid
MAX_COMMANDS = 10                   # команд в объявлении не больше
MAX_ARGV = 40                       # аргументов в команде не больше
DEFAULT_TIMEOUT_S = 600             # общий бюджет на все команды
TIMEOUT_MIN_S, TIMEOUT_MAX_S = 10, 1800
LOG_LIMIT = 2 << 20                 # журнал проверки не больше 2 МиБ
TAIL_BYTES = 4096                   # хвост вывода текущей команды в памяти
POLL_S = 0.2                        # шаг цикла чтения трубы
KILL_GRACE_S = 3                    # SIGTERM → 3 с → SIGKILL
DRAIN_S = 2                         # дочитывание трубы после убийства группы, не дольше
TAIL_LIMIT_CHARS = 1500             # tail в итоге
ARGV_LIMIT_CHARS = 200              # failed_argv в итоге
MAX_CHECKER_PATHS = 50              # путей-кандидатов из argv не больше
CHECKER_PATH_CHARS = 300            # кандидат длиннее — не путь
CHECKERS_FILES_LIMIT = 5            # имён изменённых файлов в итоге
CHECKERS_FILE_CHARS = 200           # каждое имя в итоге
MAX_CHECKER_FILES = 2000            # файлов базы под сверку; больше — «неизвестно»
CHECKER_FILE_MAX_BYTES = 16 * 1024 * 1024  # файл проверки крупнее считается изменённым
CHECKER_TOTAL_MAX_BYTES = 128 * 1024 * 1024  # всего под сверку; больше — «неизвестно»

TRUNCATION_MARK = "[hw-check: вывод обрезан, дальше отброшено]\n"


def parse_declaration(raw: str | None) -> dict:
    """Объявление проверок: dict с commands (и необязательным timeout_s) либо
    {"status": "none"|"invalid", ...}. Лишние ключи игнорируются."""
    if raw is None:
        return {"status": "none"}
    if len(raw.encode("utf-8")) > MAX_DECL_BYTES:
        return {"status": "invalid", "why": "объявление больше 16 КиБ"}
    try:
        decl = json.loads(raw)
    except ValueError:
        return {"status": "invalid", "why": "битый JSON"}
    if not isinstance(decl, dict):
        return {"status": "invalid", "why": "не JSON-объект"}
    commands = decl.get("commands")
    if not isinstance(commands, list) or not (1 <= len(commands) <= MAX_COMMANDS):
        return {"status": "invalid", "why": "commands: нужен список из 1..10 команд"}
    for command in commands:
        if not isinstance(command, list) or not (1 <= len(command) <= MAX_ARGV):
            return {"status": "invalid", "why": "команда: список из 1..40 аргументов"}
        for arg in command:
            if not isinstance(arg, str) or not arg or "\0" in arg:
                return {"status": "invalid", "why": "аргумент: непустая строка без NUL"}
    timeout = DEFAULT_TIMEOUT_S
    if "timeout_s" in decl:
        value = decl["timeout_s"]
        # NaN и бесконечность json.loads принимает; срок NaN не истёк бы никогда
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return {"status": "invalid", "why": "timeout_s: конечное число"}
        timeout = min(max(value, TIMEOUT_MIN_S), TIMEOUT_MAX_S)
    return {"commands": commands, "timeout_s": timeout}


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGTERM группе, не дольше KILL_GRACE_S ждём лидера, затем SIGKILL группе ВСЕГДА:
    потомок, игнорирующий SIGTERM, переживает лидера и продолжал бы менять файлы.
    Лидера ждём без снятия статуса (WNOWAIT): пока он зомби, номер группы не может
    достаться чужому процессу, и SIGKILL бьёт только по своей группе."""
    _signal_group(proc, signal.SIGTERM)
    grace_until = time.monotonic() + KILL_GRACE_S
    while time.monotonic() < grace_until:
        try:
            if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                break
        except ChildProcessError:
            break
        time.sleep(0.05)
    _signal_group(proc, signal.SIGKILL)
    # статус уже решён (timeout или cancelled): не дождались — rc останется None
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=10)


def _open_log(log_path) -> int:
    """Новый обычный файл журнала 0600. Всё, что лежало на этом месте (FIFO без
    читателя повесил бы открытие навсегда, ссылка увела бы запись), убирается, а
    O_EXCL с O_NOFOLLOW создают файл заново и ничего чужого не открывают."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(log_path)
    return os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)


def _bool_or_none(text: str | None) -> bool | None:
    """None (отказ git) остаётся None; непустой вывод — True."""
    return None if text is None else bool(text.strip())


def _has_control(text: str) -> bool:
    """Управляющий знак или след замены при декодировании: такое имя из текстового
    вывода git восстановить нельзя (читатель переводит \\r в \\n, битые байты — в U+FFFD)."""
    return any(ord(ch) < 32 or ord(ch) == 127 or ch == "\ufffd" for ch in text)


def _checker_candidates(commands) -> tuple[list[str], bool]:
    """Элементы argv объявленных команд, похожие на относительный путь: не флаг,
    не абсолютный и не уходящий вверх, после normpath, без повторов, не больше
    MAX_CHECKER_PATHS. Имя может оказаться и файлом, и каталогом — уточняет ls-tree.
    Второе значение — «есть путь, который сверить нельзя»: управляющий знак в имени,
    слишком длинный элемент, кандидатов больше предела."""
    seen: set[str] = set()
    out: list[str] = []
    unknown = False
    for argv in commands:
        for arg in argv:
            if not arg or "\0" in arg or arg[0] in "/-":
                continue
            if len(arg) > CHECKER_PATH_CHARS:
                unknown = True                  # слишком длинный: не сверяется
                continue
            norm = posixpath.normpath(arg)
            # выход за корень — «..» и «../…»; имя «..check.py» — обычный путь
            if norm in (".", "..") or norm.startswith("../") or norm in seen:
                continue
            if _has_control(norm):
                unknown = True
                continue
            if len(out) >= MAX_CHECKER_PATHS:
                unknown = True                  # за пределом: в эталон не попадёт
                continue
            seen.add(norm)
            out.append(norm)
    return out, unknown


def _blob_id(data: bytes, hex_len: int) -> str | None:
    """Идентификатор blob, как его считает git: sha1 (40 знаков) или sha256 (64)."""
    algo = {40: "sha1", 64: "sha256"}.get(hex_len)
    if algo is None:
        return None
    digest = hashlib.new(algo)
    digest.update(b"blob %d\0" % len(data))
    digest.update(data)
    return digest.hexdigest()


def _worktree_differs(root: str, path: str, mode: str, sha: str) -> bool | None:
    """Отличается ли путь рабочего дерева от записи эталона.

    Файл читается напрямую, мимо git: индекс, .git/config и фильтры — часть
    недоверенной рабочей папки (флаги assume-unchanged и skip-worktree прятали
    правку от git diff). True — отличается или сверить нельзя по вине дерева
    (нет файла, другой тип, каталог подменён ссылкой, слишком большой);
    None — запись не сверяется: подмодуль, неизвестный хеш, а также ссылка с
    прежним текстом — что лежит за ней, эталон не знает."""
    full = os.path.join(root, path)
    parent = os.path.dirname(full)
    try:
        if os.path.realpath(parent) != parent:
            return True                         # каталог на пути подменён ссылкой
        info = os.lstat(full)
        if mode == "120000":
            if not stat.S_ISLNK(info.st_mode):
                return True
            actual = _blob_id(os.fsencode(os.readlink(full)), len(sha))
            return True if actual is not None and actual != sha else None
        if mode not in ("100644", "100755"):
            return None                         # подмодуль и прочее: не сверяется
        if not stat.S_ISREG(info.st_mode):
            return True
        if bool(info.st_mode & 0o100) != (mode == "100755"):
            return True
        if info.st_size > CHECKER_FILE_MAX_BYTES:
            return True
        fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return True
            chunks = []
            total = 0
            while total <= CHECKER_FILE_MAX_BYTES:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
        finally:
            os.close(fd)
        if total > CHECKER_FILE_MAX_BYTES:
            return True
        actual = _blob_id(b"".join(chunks), len(sha))
        return None if actual is None else actual != sha
    except OSError:
        return True


def _base_entries(git_read, cwd, head, paths) -> tuple[list[tuple[str, str, str]] | None, bool]:
    """Эталон путей (файлов или каталогов) из коммита head: записи (режим, хеш, имя).
    Зовётся только ДО запуска исполнителя, пока .git доверенный. Первое значение None —
    git отказал; второе — «часть записей сверить нельзя» (их слишком много, имя с
    управляющим знаком)."""
    listed = git_read(cwd, "--literal-pathspecs", "ls-tree", "-r", "-z", head, "--", *paths)
    if listed is None:
        return None, True
    unknown = False
    entries: list[tuple[str, str, str]] = []
    raw = [entry for entry in listed.split("\0") if entry]
    if len(raw) > MAX_CHECKER_FILES:
        raw, unknown = raw[:MAX_CHECKER_FILES], True
    for entry in raw:
        meta, tab, name = entry.partition("\t")
        fields = meta.split(" ")
        if not tab or len(fields) != 3 or not name or _has_control(name):
            unknown = True
            continue
        entries.append((fields[0], fields[2], name))
    return entries, unknown


def _compare(cwd, etalon) -> tuple[bool | None, list[str]]:
    """Сверить рабочее дерево с эталоном из снимка; git не вызывается вовсе.
    None — сверить не удалось; найденная правка важнее неизвестности: тогда True.
    Новый файл, добавленный в объявленный каталог, не виден — сверяются файлы эталона."""
    entries, unknown, *rest = etalon
    missing = rest[0] if rest else ()
    if entries is None:
        return None, []
    root = os.path.realpath(cwd)
    changed: list[str] = []
    budget = CHECKER_TOTAL_MAX_BYTES
    for mode, sha, name in entries:
        with contextlib.suppress(OSError):
            budget -= os.lstat(os.path.join(root, name)).st_size
        if budget < 0:
            unknown = True                      # объявлен слишком большой каталог
            break
        differs = _worktree_differs(root, name, mode, sha)
        if differs is None:
            unknown = True
        elif differs:
            changed.append(name)
    for candidate in missing:
        if os.path.lexists(os.path.join(root, candidate)):
            unknown = True
            break
    if changed:
        return True, changed
    return (None if unknown else False), []


def snapshot(cwd, git_read) -> dict:
    """Снимок для проверки: снимается ДО запуска исполнителя и живёт только в памяти
    hw-run. После исполнителя .git рабочей папки недоверенный (объекты, индекс, ссылки,
    настройки можно переписать), поэтому и текст объявления, и эталон файлов берутся
    отсюда, а не из git."""
    head = (git_read(cwd, "rev-parse", "HEAD") or "").strip() or None
    return snapshot_at(cwd, head, git_read)


def snapshot_at(cwd, head, git_read) -> dict:
    """Снимок от заданного коммита (в hw-run — только через snapshot до исполнителя)."""
    snap: dict = {"head": head, "declaration": None,
                  "decl": (None, True), "checkers": (None, True, [])}
    if not head:
        return snap
    # Корень репозитория — из уже известного пути cwd и ответа --show-cdup (только «../»):
    # имя корня через git не перекодируется (\r, не-UTF-8 в пути не искажают его).
    # Внутри .git --show-cdup отвечает пусто: сначала git должен подтвердить рабочее дерево.
    answer = git_read(cwd, "rev-parse", "--is-inside-work-tree", "--show-cdup")
    repo_root = None
    found = re.fullmatch(r"true\n((?:\.\./)*)\n?", answer or "")
    if found:
        repo_root = os.path.normpath(os.path.join(os.path.realpath(cwd), found.group(1)))
    if repo_root is None:
        snap["status"] = "error"
        snap["why"] = "git_decl_tree_failed"
        return snap
    snap["decl_root"] = repo_root
    decl_entries, decl_unknown = _base_entries(git_read, repo_root, head, [DECL_PATH])
    if decl_entries is None or decl_unknown:
        snap["status"] = "error"
        snap["why"] = "git_decl_tree_failed"
        return snap
    if not decl_entries:
        return snap
    snap["decl"] = (decl_entries, decl_unknown)
    snap["declaration"] = git_read(cwd, "show", f"{head}:{DECL_PATH}")
    if snap["declaration"] is None:
        snap["status"] = "error"
        snap["why"] = "git_decl_show_failed"
        return snap
    parsed = parse_declaration(snap["declaration"])
    if "status" in parsed:                      # none | invalid: сверять нечего
        return snap
    candidates, unknown = _checker_candidates(parsed["commands"])
    if candidates:
        entries, partial = _base_entries(git_read, cwd, head, candidates)
        missing_candidates: list[str] = []
        if entries is not None:
            # Путь есть в рабочей папке, а дерево базы за него не ручается
            # (неотслеживаемый файл, путь через каталог-ссылку): эталона нет.
            # Рабочая папка в этот момент ещё доверенная — исполнитель не запускался.
            names = [name for _mode, _sha, name in entries]
            for candidate in candidates:
                covered = any(name == candidate or name.startswith(candidate + "/")
                              for name in names)
                if not covered:
                    if os.path.lexists(os.path.join(cwd, candidate)):
                        partial = True
                    else:
                        missing_candidates.append(candidate)
        snap["checkers"] = (entries, partial or unknown, missing_candidates)
    else:
        snap["checkers"] = ([], unknown, [])
    return snap


def _marks(cwd, pre) -> dict:
    """Отметки об отличии проверки от базового коммита по снимку. Вычисление не роняет
    проверку: любое исключение — None и пустой список."""
    try:
        decl_root = pre.get("decl_root") or cwd
        declaration = _compare(decl_root, pre["decl"])[0]
    except Exception:  # noqa: BLE001 — отметка не роняет проверку никогда
        declaration = None
    try:
        state, changed = _compare(cwd, pre["checkers"])
        files = [hw_events.scrub_secrets(name)[:CHECKERS_FILE_CHARS]
                 for name in changed[:CHECKERS_FILES_LIMIT]]
    except Exception:  # noqa: BLE001
        state, files = None, []
    return {"declaration_changed": declaration, "checkers_changed": state,
            "checkers_changed_files": files}


def run(cwd, pre, *, git_read, env=None, log_path, cancelled=lambda: False) -> dict:
    """Выполнить в cwd команды объявления из снимка pre (см. snapshot).

    Объявление и эталон файлов проверки берутся только из снимка, снятого до
    запуска исполнителя: после него git рабочей папки эталоном не служит. Нет
    снимка — итог error, чтения «задним числом» нет. git_read — читатель git в
    форме hw_run._git_read, здесь он нужен лишь для справочных head и dirty;
    env — окружение команд (то же, с которым запускался исполнитель); log_path —
    файл журнала (права 0600); cancelled — опрос отмены задания в цикле чтения.
    """
    started = time.monotonic()
    if not isinstance(pre, dict) or not pre.get("head"):
        return {"status": "error", "why": "no_snapshot"}
    if pre.get("status") == "error":
        return {"status": "error", "why": pre.get("why", "declaration_read_failed")}
    base_head = pre["head"]
    parsed = parse_declaration(pre.get("declaration"))
    if "status" in parsed:  # none | invalid: дальше ничего не запускается
        return parsed
    commands = parsed["commands"]
    # Сверка — до первой команды: файл проверки, который сам возвращает себе
    # исходные байты и выходит с 0, после команд выглядел бы нетронутым.
    marks = _marks(cwd, pre)
    deadline = started + parsed["timeout_s"]
    try:
        handle = _open_log(log_path)
    except OSError as exc:  # сбой журнала — итог error, команды не запускаются
        return {"status": "error", "why": f"{type(exc).__name__}: {Path(log_path).name}"}
    log_bytes = 0

    def write_log(data: bytes) -> None:
        """Дописать в журнал не больше LOG_LIMIT байт, дальше одна пометка."""
        nonlocal log_bytes
        if log_bytes >= LOG_LIMIT:
            return
        if log_bytes + len(data) <= LOG_LIMIT:
            os.write(handle, data)
            log_bytes += len(data)
            return
        os.write(handle, data[:LOG_LIMIT - log_bytes])
        os.write(handle, TRUNCATION_MARK.encode())
        log_bytes = LOG_LIMIT

    status, failed, result_rc, failed_argv, fail_tail = "green", None, None, None, b""
    why = None
    proc = None
    try:
        for number, argv in enumerate(commands, 1):
            write_log(f"$ {' '.join(argv)}\n".encode())
            cur_tail = b""
            try:
                proc = subprocess.Popen(
                    argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as exc:  # не запустилась: почему и что
                status, failed, result_rc, failed_argv = "error", number, None, argv
                write_log(f"{type(exc).__name__}: {argv[0]}\n".encode())
                why = f"{type(exc).__name__}: {argv[0]}"
                break
            stop = None  # "timeout" | "cancelled"
            eof = False
            fd = proc.stdout.fileno()
            try:
                while True:
                    # Срок и отмена решаются в одном цикле и при чтении трубы, и после её
                    # закрытия: команда, закрывшая вывод и уснувшая, отмену тоже слышит.
                    if time.monotonic() >= deadline:
                        stop = "timeout"
                        break
                    if cancelled():
                        stop = "cancelled"
                        break
                    if eof:
                        if proc.poll() is not None:
                            break  # команда кончилась сама
                        time.sleep(POLL_S)
                        continue
                    ready, _, _ = select.select([fd], [], [], POLL_S)
                    if not ready:
                        continue
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        eof = True
                        continue
                    cur_tail = (cur_tail + chunk)[-TAIL_BYTES:]
                    write_log(chunk)
                if stop is not None:
                    status, failed, failed_argv = stop, number, argv
                    _kill_group(proc)
                    # Хвост после убийства дочитывается не дольше DRAIN_S: потомок, ушедший
                    # в свою сессию, держит трубу открытой, и чтение до EOF не кончилось бы.
                    drain_until = time.monotonic() + DRAIN_S
                    while not eof and time.monotonic() < drain_until:
                        ready, _, _ = select.select([fd], [], [], POLL_S)
                        if not ready:
                            continue
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        cur_tail = (cur_tail + chunk)[-TAIL_BYTES:]
                        write_log(chunk)
                code = proc.returncode  # убитая группа: минус номер сигнала или None
            finally:
                if proc.poll() is None:  # исключение посреди чтения: живую команду не бросаем
                    _kill_group(proc)
                proc.stdout.close()
                proc = None
            if status in ("timeout", "cancelled"):
                result_rc, fail_tail = code, cur_tail  # убитая группа: минус номер сигнала
                break
            if code != 0:
                status, failed, result_rc = "red", number, code
                failed_argv, fail_tail = argv, cur_tail
                break
    except OSError as exc:  # сбой записи журнала и другие ошибки ввода-вывода
        if proc is not None and proc.poll() is None:  # живую команду не бросаем
            _kill_group(proc)
        os.close(handle)
        return _final(started, "error", git_read, cwd, base_head, commands, log_path, marks,
                      why=f"{type(exc).__name__}: {exc}")
    os.close(handle)
    tail_text = hw_events.scrub_secrets(
        fail_tail.decode("utf-8", errors="replace"))[:TAIL_LIMIT_CHARS]
    return _final(started, status, git_read, cwd, base_head, commands, log_path, marks,
                  failed=failed, result_rc=result_rc, failed_argv=failed_argv,
                  tail_text=tail_text, why=why)


def _final(started, status, git_read, cwd, base_head, commands, log_path, marks, *,
           failed=None, result_rc=None, failed_argv=None, tail_text=None, why=None) -> dict:
    """Итог с общими полями; для не-green — ещё и поля упавшей команды."""
    result = {
        "status": status,
        "declared_at": base_head,
        "head": (git_read(cwd, "rev-parse", "HEAD") or "").strip() or None,
        "dirty": _bool_or_none(git_read(cwd, "status", "--porcelain")),
        **marks,
        "commands": len(commands),
        "elapsed_s": round(time.monotonic() - started, 2),
        "log": str(log_path),
    }
    if why is not None:
        result["why"] = why
    if status != "green":
        result.update(
            failed=failed,
            failed_argv=hw_events.scrub_secrets(" ".join(failed_argv or []))[:ARGV_LIMIT_CHARS],
            rc=result_rc,
            tail=tail_text,
        )
    return result
