"""hw_scores: оценки связок «агент + модель + уровень» под тип задачи.

Одно хранилище — ${XDG_STATE_HOME:-~/.local/state}/hw-run/scores.jsonl, общее для всех
репозиториев; каждая запись — одна JSON-строка. Пишут его только четыре точки: hw-run после
завершения задания (kind: run), `hw-run score` (kind: verdict: ручной по заданию или
`--reconcile` — по слитому PR, с полем source), маршрут ревью `--reviews` у review-задания
(kind: verdict с source: review и sha — head_end проверенного задания, #663) и `hw-run council
record|revoke` (kind: council и council_revoked — советы, #672). Читают `hw-run stats`, `hw-run suggest` и
допуск воркеров claude (`claude_worker_share`: доля запусков implementation за 7 дней, ADR 0004);
подсказка только печатает, `task` модель сам не меняет.

Конфиг — блок `scoring:` в roster.yaml (docs/HW_RUN_SCORES.md). Имен моделей в этом
модуле нет. Путь хранилища берётся из окружения в момент вызова, поэтому тесты идут
на временном HOME/XDG_STATE_HOME. Сбой записи оценки не меняет результат задания.
"""

from __future__ import annotations

import errno
import datetime
import fcntl
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from collections import Counter, deque
from collections.abc import Sequence
from pathlib import Path
from fractions import Fraction
from statistics import median

import yaml

TASK_TYPES = ("code", "large", "check", "review")
# Вид работы (#662): что делало задание. Отдельное поле work_kind в квитанциях и записях
# (схема только дополняется; kind остался меткой run/verdict). Лестницы и роль остаются на
# типе задачи: review/check — свои, остальные виды — worker `code`; `large` из вида не
# выводится, старый --task-type продолжает работать. Чужой вид читатель пропускает.
WORK_KINDS = ("bugfix", "feature", "refactor", "review", "check", "docs", "infra", "data", "chore", "research",
              "council",  # council — ответ участника совета (#672), метрики связок не искажает
              "render")  # отрисовка (Blender, Figma, Canva): единственный вид, где воркеры — astra-codex и opus-claude (владелец 22.12.2026)
TYPE_WORK_KIND = {"code": "feature", "large": "feature", "check": "check", "review": "review"}
KIND_TASK_TYPE = {kind: ("review" if kind == "review" else "check" if kind == "check" else "code")
                  for kind in WORK_KINDS}
DEFAULT_SCORING = {
    "min_samples": 5, "threshold": 0.7, "half_life_days": 14.0,
    "quality_threshold": 0.7, "speed_min_samples": 5, "speed_weight": 0.3,
    "rework_margin": 1.0,  # цена принятого: допуск, меньше которого дешёвая ступень не уступает (04.12.2026)
    "council_hold_days": 14,  # совет оценивается по связанной работе через 14 дней (#672)
    "promote_margin": 0.05,  # откат подъёма версии: оценка ниже прежней больше этого порога (PR-4)
}
REPO_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
# Форма записи хранилища (C3/S2): поля ключа — строки по этому шаблону, числа — числа в
# разумных пределах, перечисления — только свои значения; чужая запись пропускается читателем.
SAFE_FIELD_RE = re.compile(r"[A-Za-z0-9._/:#-]{1,96}")
KEY_FIELDS = ("agent", "model", "effort", "task_type", "switched_from", "school", "kit")
# Школа запуска (#665) и комплект запуска (#666): поля пишутся с записями, сделанными после
# школ/комплектов; записи без них читаются группой «неизвестно» (record_school/record_kit),
# а не теряются и не переписываются.
UNKNOWN_SCHOOL = "неизвестно"
UNKNOWN_KIT = "неизвестно"
TEXT_FIELDS = ("repo", "job_id", "chain", "status", "reason", "sha")  # строка без управляющих символов
# Перечисления — только свои значения; чужая запись пропускается читателем. source — откуда
# вердикт: pr_merge ставит `score --reconcile` по слитому PR; у ручного `score` поля нет;
# review — маршрут ревью (--reviews у review-задания, #663). task_mode — режим квитанции
# записи run (implementation|review): тип задачи задаётся флагом и может быть check у ревью,
# поэтому «задание без вердикта» считается по режиму, а не по типу (#663, находка 5).
# kind: council и council_revoked — советы (#672); их форму проверяет _council_well_formed.
ENUM_FIELDS = {"kind": ("run", "verdict", "council", "council_revoked"), "work_kind": WORK_KINDS,
               "verdict": ("accept", "return"),
               "owner": ("good", "bad"), "tokens_source": ("reported", "estimated"),
               "source": ("pr_merge", "pr_sequence", "review"), "task_mode": ("review", "implementation"),
               "effort_source": ("explicit", "runner", "default")}
MAX_TOKENS = 10**9
MAX_PRIOR_STARTS = 4  # шаг вниз и три повтора 1302 — самый длинный путь
NUMBER_LIMITS = {
    "ts": (0, 4_102_444_800),          # до 2100 года
    "started_at": (0, 4_102_444_800),
    "rc": (-10_000, 10_000),
    "elapsed_s": (0, 2_592_000),        # месяц
    "chairman_elapsed_s": (0, 2_592_000),  # #672: время председателя — те же пределы
    "answer_chars": (0, 100_000_000),
    "tokens": (0, MAX_TOKENS),
    "chairman_tokens": (0, MAX_TOKENS),    # #672
    "tokens_per_s": (0, 1_000_000),
    "preamble_bytes": (0, 1_000_000),   # #664: размер преамбулы запуска (скилл ≤ 16 KiB)
    "rate_limit_1302_concurrent": (0, 10_000),
    "waited_s": (0, 2_592_000),
}
class ScoresError(Exception):
    """Отказ чтения хранилища или плохой конфиг scoring: CLI отвечает отказом."""


class NoReviewer(ScoresError):
    """Подбор прочитал всё и не нашёл допустимого ревьюера; прочие ScoresError — сбой самого подбора."""


# Форма записей совета (#672): sha256 вопроса — 64 hex-знака, решение — строка до 120 знаков.
QUESTION_SHA_RE = re.compile(r"[0-9a-f]{64}")
DECISION_LIMIT = 120
COUNCIL_KINDS = ("council", "council_revoked")


# --- границы хранилища и чтения (находки C1/C2/S3/S4/S5/S6) --------------------------------------

STORE_LIMIT_BYTES = 20 * 1024 * 1024  # файл больше — читаем хвост с первой целой строки
LINE_LIMIT_BYTES = 4 * 1024           # строка длиннее — пропускается
RECORD_LIMIT = 100_000                # записей больше — берутся последние
LOCK_WAIT_S = 2.0                     # попытки flock; дольше — отказ записи, задание не страдает


def _open_private_directory(path: Path) -> int:
    """fd каталога хранилища: O_DIRECTORY|O_NOFOLLOW, владелец и 0700 проверяются по fstat.
    Файл потом открывается с dir_fd, поэтому подмена каталога после проверки не работает (S6)."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise PermissionError(errno.EACCES, "scores directory is not private and owned")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _lock_exclusive(fd: int, wait_s: float = LOCK_WAIT_S) -> None:
    """flock(LOCK_EX) без блокировки потока: повтор до wait_s (по умолчанию LOCK_WAIT_S), дальше
    отказ (S3) — зависший соседний писатель не подвешивает задание."""
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError:
            left = deadline - time.monotonic()
            if left <= 0:
                raise
            time.sleep(min(0.05, left))


def _write_all_under_lock(fd: int, line: bytes) -> None:
    """Цикл os.write до полной записи (C2); при ошибке — откат к исходному размеру через
    ftruncate под flock: битая полустрока в хранилище не остаётся."""
    size_before = os.fstat(fd).st_size
    view = memoryview(line)
    try:
        while view:
            written = os.write(fd, view)
            view = view[written:]
    except OSError:
        try:
            os.ftruncate(fd, size_before)
        except OSError:
            pass  # откат не удался — всё равно сообщаем про исходную ошибку записи
        raise


# --- путь и хранилище --------------------------------------------------------------------------


def scores_path() -> Path:
    """${XDG_STATE_HOME:-~/.local/state}/hw-run/scores.jsonl; env читается в момент вызова."""
    base = os.environ.get("XDG_STATE_HOME") or Path(os.environ.get("HOME") or Path.home()) / ".local" / "state"
    return Path(base) / "hw-run" / "scores.jsonl"


_WAITS_TAIL_BYTES = 4 * 1024 * 1024  # журнал ждущих только растёт: читаем хвост


def waits_path() -> Path | None:
    """waits.jsonl рядом с файлами permit: формула — slot_dir() из
    orchestration/hw_permit_paths.py (возврат 2 Codex: лёгкий модуль без побочных
    эффектов импорта — сам hw_permit на импорте разбирает лимиты и падает на
    плохом env, а stats — только чтение; дом учётной записи, а не $HOME —
    возврат 1 Codex; равенство с hw_permit.SLOT_DIR пинится тестом). Сбой
    определения пути — None, сводка ставит пометку."""
    folder = str(Path(__file__).resolve().parents[2] / "orchestration")
    if folder not in sys.path:
        sys.path.insert(0, folder)
    try:
        import hw_permit_paths  # формула дом permit, без разбора лимитов
    except Exception:  # noqa: BLE001 — чтение не должно падать от чужого env
        return None
    try:  # NSS/дом учётной записи может отказать — пометка в сводке, не исключение
        return hw_permit_paths.slot_dir() / "waits.jsonl"
    except Exception:  # noqa: BLE001 — возврат 3 Codex
        return None


def _short_repo(name) -> str:
    """Короткое имя (последний компонент): repo-a из owner/repo-a. Фильтр --repo
    сравнивает короткие имена с обеих сторон, поэтому owner/repo-a матчится с
    repo-a, а путь никогда не совпадает с коротким именем (возврат 1 Codex)."""
    return name.strip().rsplit("/", 1)[-1] if isinstance(name, str) else ""


def read_waits(path: str | Path | None = None) -> list[dict]:
    """Строки waits.jsonl (журнал ожидания слота, аудит П7); битые строки пропускаются.
    Файла может не быть (старый выпуск hw_permit или тихая машина) — пустой список."""
    target = Path(path) if path else waits_path()
    if target is None:  # путь журнала не определился — пусто, сводка ставит пометку (возврат 2)
        return []
    try:  # O_NONBLOCK|O_NOFOLLOW + только обычный файл: FIFO/симлинк не вешают stats (возврат 3)
        fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except (OSError, ValueError):
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return []
        size = st.st_size
        with os.fdopen(fd, "rb", closefd=False) as handle:
            if size > _WAITS_TAIL_BYTES:
                handle.seek(-_WAITS_TAIL_BYTES, os.SEEK_END)
            data = handle.read(_WAITS_TAIL_BYTES)
    except (OSError, ValueError):
        return []
    finally:
        os.close(fd)
    raw = data.decode("utf-8", errors="replace")
    if size > _WAITS_TAIL_BYTES:
        raw = raw.split("\n", 1)[-1]  # первая строка хвоста может быть обрубком
    rows = []
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def append_record(record: dict, path: str | Path | None = None, *, lock_wait_s: float = LOCK_WAIT_S,
                  skip_if=None, whole: bool = False) -> bool:
    """Дописать одну строку: каталог открывается с O_DIRECTORY|O_NOFOLLOW и проверяется
    по fstat, файл — O_APPEND|O_CREAT|O_NOFOLLOW с dir_fd (S6), затем flock(LOCK_EX) без
    блокировки потока (S3) и запись до полной строки с откатом при ошибке (C2). Каталог
    0700, файл 0600, владелец — текущий пользователь, без жёстких линков (C1/S3). Симлинк,
    не-файл или чужой/незакрытый файл отказывают (OSError), ничего не пишут.
    skip_if(records) — «запись уже есть» по текущему содержимому хранилища; проверяется ПОД
    ТЕЙ ЖЕ блокировкой, что и запись (#663, находка 2): у параллельного писателя нет окна
    между чужим чтением и записью. По умолчанию читается хвост чтения stats (read_records без
    whole); whole=True (советы #672) открывает файл O_RDWR и передаёт предикату весь журнал
    (_read_journal_full, как у claim_verdict): хвост с лимитом STORE_LIMIT_BYTES мог бы отрезать
    раннюю запись совета — уникальность council_id держит весь журнал. ScoresError из предиката
    проходит наружу (отказ записи с причиной, ничего не написано). True — записи нет,
    возвращается False; иначе True."""
    target = Path(path) if path else scores_path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_fd = _open_private_directory(target.parent)
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        fd = os.open(
            target.name,
            (os.O_RDWR if whole else os.O_WRONLY) | os.O_CREAT | os.O_NOFOLLOW
            | os.O_NONBLOCK | os.O_CLOEXEC | (0 if whole else os.O_APPEND),
            0o600,
            dir_fd=dir_fd,
        )
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "scores file is not a regular file")
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise PermissionError(errno.EACCES, "scores file must be 0600 and owned by the user")
        if st.st_nlink != 1:
            raise PermissionError(errno.EACCES, "scores file must not be hardlinked")
        _lock_exclusive(fd, lock_wait_s)
        try:
            if skip_if is not None:
                try:
                    # read_records без фильтра #754: «запись уже есть» решает журнал как есть —
                    # отфильтровать нечитаемое задание значило бы записать его дубль
                    rows = _read_journal_full(fd) if whole else read_records(target)
                except ScoresError as exc:  # чтение под блокировкой обязательно: отказ — как отказ записи
                    raise OSError(errno.EIO, "scores store is not readable under the lock") from exc
                if skip_if(rows):  # ScoresError предиката — осознанный отказ записи с причиной
                    return False
            if whole:  # после _read_journal_full смещение уже в конце; страховка от записи не в тот конец
                os.lseek(fd, 0, os.SEEK_END)
            _write_all_under_lock(fd, line)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    return True


def _text_ok(value, limit: int) -> bool:
    """Текстовое поле хранилища: строка без управляющих символов, не длиннее limit."""
    return (isinstance(value, str) and len(value) <= limit
            and not any(ord(ch) < 32 or ch == "\x7f" for ch in value))


def _council_well_formed(record) -> bool:
    """Форма записей совета (#672): обязательные поля по kind, вложенные члены — теми же
    правилами, что плоские поля. Чужая форма — запись пропускается читателем, stats не падает
    и не показывает мусор."""
    import hw_run  # лениво: регэкспы id — hw_run (цикл импортов разорван)

    cid = record.get("council_id")
    if not isinstance(cid, str) or not hw_run.SAFE_ID_RE.fullmatch(cid):
        return False
    if record.get("kind") == "council_revoked":  # обязательны council_id и причина
        return _text_ok(record.get("reason"), 256)
    members = record.get("members")
    if not isinstance(members, list) or not 2 <= len(members) <= 8:
        return False
    tasks = record.get("task_ids")
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 8:
        return False
    seen_tasks, pairs = set(), set()
    for task in tasks:
        if not isinstance(task, str) or not hw_run.TASK_ID_RE.fullmatch(task) or task in seen_tasks:
            return False
        seen_tasks.add(task)
    sha = record.get("question_sha256")
    if not isinstance(sha, str) or not QUESTION_SHA_RE.fullmatch(sha):
        return False
    chairman = record.get("chairman")
    if not isinstance(chairman, str) or not hw_run.SAFE_ID_RE.fullmatch(chairman):
        return False
    if not _text_ok(record.get("decision"), DECISION_LIMIT):
        return False
    if "repo" in record and not _text_ok(record["repo"], 256):
        return False
    for field in ("elapsed_s", "chairman_elapsed_s", "chairman_tokens"):
        value = record.get(field)
        if value is None:
            continue
        low, high = NUMBER_LIMITS[field]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            return False
    source = record.get("chairman_tokens_source")
    if source is not None and source not in ("reported", "estimated"):
        return False
    for member in members:
        if not isinstance(member, dict):
            return False
        agent, model = member.get("agent"), member.get("model")
        if not isinstance(agent, str) or not hw_run.SAFE_ID_RE.fullmatch(agent):
            return False
        if not isinstance(model, str) or not SAFE_FIELD_RE.fullmatch(model):
            return False
        if (agent, model) in pairs:
            return False
        pairs.add((agent, model))
        effort = member.get("effort")
        if effort is not None and (not isinstance(effort, str) or not SAFE_FIELD_RE.fullmatch(effort)):
            return False
        for field in ("elapsed_s", "tokens"):
            value = member.get(field)
            if value is None:
                continue
            low, high = NUMBER_LIMITS[field]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                return False
        source = member.get("tokens_source")
        if source is not None and source not in ("reported", "estimated"):
            return False
        grade = member.get("grade")
        if grade is not None and (isinstance(grade, bool) or not isinstance(grade, int)
                                  or not 1 <= grade <= 5):
            return False
        # нет ответа — grade null и вместе с ним токены и время
        if grade is None and (member.get("tokens") is not None or member.get("elapsed_s") is not None):
            return False
        job_id = member.get("job_id")
        if job_id is not None and (not isinstance(job_id, str) or not hw_run.SAFE_ID_RE.fullmatch(job_id)):
            return False
    return chairman not in {member["agent"] for member in members}


def _well_formed(record) -> bool:
    """Форма записи хранилища (C3/S2, включая поля скорости): словарь с числом ts;
    поле ключа — строка ^[A-Za-z0-9._/:#-]{1,96}$; числа — числа в разумных пределах;
    tokens_source — reported|estimated. Для советов (#672) — своя форма по kind
    (_council_well_formed). Чужая форма — запись пропускается: читатель не падает и не
    пропускает мусор дальше в stats/suggest."""
    if not isinstance(record, dict):
        return False
    ts = record.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not 0 <= ts <= NUMBER_LIMITS["ts"][1]:
        return False
    if record.get("kind") in ("council", "council_revoked"):
        return _council_well_formed(record)
    for field, value in record.items():
        if value is None or field == "ts":
            continue
        if field in KEY_FIELDS:
            if not isinstance(value, str) or not SAFE_FIELD_RE.fullmatch(value):
                return False
        elif field in TEXT_FIELDS:
            if not _text_ok(value, 256):
                return False
        elif field in ENUM_FIELDS:
            if value not in ENUM_FIELDS[field]:
                return False
        elif field in NUMBER_LIMITS:
            low, high = NUMBER_LIMITS[field]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                return False
        elif field == "prior_starts":
            if (not isinstance(value, list) or len(value) > MAX_PRIOR_STARTS
                    or not all(_valid_start(start) for start in value)):
                return False
        elif field == "effort_match" and not isinstance(value, bool):
            return False
    return True


def _well_formed_reader_fd(fd: int) -> None:
    """После O_NONBLOCK-открытия убеждаемся, что это обычный файл (S4): FIFO и прочие
    не-файлы отказывают, а не читаются."""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise ScoresError("хранилище оценок — не обычный файл")


def read_records(path: str | Path | None = None) -> list[dict]:
    """Все записи; битые строки пропускаются. Открытие с O_NONBLOCK (FIFO не подвешивает,
    S4) и O_NOFOLLOW; каталог проверяется до файла (S6). Лимиты чтения (S5): файл больше
    STORE_LIMIT_BYTES — читается хвост с первой целой строки, строка длиннее
    LINE_LIMIT_BYTES — пропуск, берутся последние RECORD_LIMIT записей."""
    target = Path(path) if path else scores_path()
    try:
        dir_fd = _open_private_directory(target.parent)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ScoresError(f"хранилище оценок не читается: {exc.strerror}") from exc
    try:
        try:
            fd = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise ScoresError(f"хранилище оценок не читается: {exc.strerror}") from exc
    finally:
        os.close(dir_fd)
    try:
        _well_formed_reader_fd(fd)
    except BaseException:
        os.close(fd)  # ещё не передан fdopen
        raise
    records = deque(maxlen=RECORD_LIMIT)
    with os.fdopen(fd, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        start = max(0, size - STORE_LIMIT_BYTES)
        handle.seek(start)
        remaining = size - start
        skip = bool(start)
        while remaining:
            raw = handle.readline(min(remaining, LINE_LIMIT_BYTES + 1))
            if not raw:
                break
            remaining -= len(raw)
            if skip or len(raw) > LINE_LIMIT_BYTES:
                skip = not raw.endswith(b"\n")
                continue
            if not raw.strip():
                continue
            try:
                record = json.loads(raw.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                continue
            if isinstance(record, dict):
                elapsed = record.get("elapsed_s")
                if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and 0 <= elapsed < 0.001:
                    record["elapsed_s"] = None
            if isinstance(record, dict) and record.get("tokens_per_s") is not None:
                speed = record["tokens_per_s"]
                low, high = NUMBER_LIMITS["tokens_per_s"]
                if isinstance(speed, bool) or not isinstance(speed, (int, float)) or not low <= speed <= high:
                    record["tokens_per_s"] = None
            if _well_formed(record):
                records.append(record)
    return list(records)


# --- ключ записи и имя репозитория ---------------------------------------------------------------


def _school_label(school: str) -> str:
    """Имя школы в выводе stats: своя метка «неизвестно» — как есть (кириллица, не данные
    хранилища), имя из записи — через _visible."""
    return school if school == UNKNOWN_SCHOOL else _visible(school)


def _kit_label(kit: str) -> str:
    """Имя комплекта в выводе stats (#666): тот же контракт, что у школ."""
    return kit if kit == UNKNOWN_KIT else _visible(kit)


def record_school(record: dict) -> str:
    """Школа запуска записи (kind: run и verdict с ней); записи до школ поля не имеют —
    «неизвестно», отдельная группа, чтобы история не ломала отчёты."""
    school = record.get("school") if isinstance(record, dict) else None
    return school if isinstance(school, str) and school else UNKNOWN_SCHOOL


def record_kit(record: dict) -> str:
    """Комплект запуска записи (#666, kind: run); записи до комплектов поля не имеют —
    «неизвестно», как у школ."""
    kit = record.get("kit") if isinstance(record, dict) else None
    return kit if isinstance(kit, str) and kit else UNKNOWN_KIT


def normalize_task_type(task_type: str | None, task_mode: str | None) -> str:
    """Без флага: implementation → code, review → review; неизвестное — как отсутствие флага."""
    if task_type in TASK_TYPES:
        return task_type
    return "review" if task_mode == "review" else "code"


def task_type_of_kind(kind: str | None) -> str | None:
    """Тип задачи (лестница, роль, ключ оценок) из вида работы: review/check — сами,
    остальные — worker `code`; неизвестный вид — None (тип берётся из режима)."""
    return KIND_TASK_TYPE.get(kind)


def work_kind_of_type(task_type: str | None, task_mode: str | None = None) -> str:
    """Вид работы из старого типа: code/large → feature, check/review — сами; без типа —
    по режиму (старые значения --task-type принимаются и отображаются новыми)."""
    return TYPE_WORK_KIND.get(normalize_task_type(task_type, task_mode), "feature")


def safe_repo_name(name: str) -> str:
    """Имя репо обязана проходить ^[A-Za-z0-9._-]{1,64}$, иначе "unknown"."""
    return name if REPO_NAME_RE.fullmatch(name or "") else "unknown"


def repo_name_from_url(url: str) -> str:
    """Последний компонент пути git-URL: без схемы, хоста, учётных данных и .git."""
    text = (url or "").strip().rstrip("/")
    if text.endswith(".git"):
        text = text[: -len(".git")]
    return re.split(r"[/:]", text)[-1]


GIT_READ_LIMIT = 64 * 1024  # S7: лимит чтения одного файла git-метаданных


def _read_text_limited(path: Path, limit: int = GIT_READ_LIMIT) -> str | None:
    """Текст небольшого служебного файла (S7): O_NOFOLLOW|O_NONBLOCK, только обычный файл,
    не больше limit байт. Симлинк, не-файл или ошибка — None, а не падение."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                return None
        except OSError:
            os.close(fd)
            return None
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return None


def _shared_git_dir(workdir: Path) -> Path | None:
    """Общий каталог .git для рабочего каталога (S7), git не запускается: обычный каталог
    .git; для worktree — файл .git со строкой gitdir:, общий каталог — через commondir
    (относительный путь считается от gitdir). Выше корня не поднимаемся."""
    base = workdir
    for _ in range(64):
        dot_git = base / ".git"
        if dot_git.is_dir():
            return dot_git
        text = _read_text_limited(dot_git)
        if text is not None:  # .git — файл с указанием на gitdir (worktree)
            line = next((l for l in text.splitlines() if l.startswith("gitdir:")), None)
            gitdir = line.split(":", 1)[1].strip() if line else ""
            if gitdir:
                if not os.path.isabs(gitdir):
                    gitdir = os.path.normpath(str(base / gitdir))
                common = _read_text_limited(Path(gitdir) / "commondir")
                shared = common.strip().splitlines()[0].strip() if common and common.strip() else ""
                if shared:
                    if not os.path.isabs(shared):
                        shared = os.path.normpath(os.path.join(gitdir, shared))
                    return Path(shared)
                return Path(gitdir)
        parent = base.parent
        if parent == base:
            return None
        base = parent
    return None


def _origin_url(config_path: Path) -> str | None:
    """url удалённого origin из текста .git/config: секция [remote "origin"], ключ url
    (первое значение). Другие секции и ключи не трогаем; файла нет — None."""
    text = _read_text_limited(config_path)
    if not text:
        return None
    section = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section == 'remote "origin"':
            key, sep, value = line.partition("=")
            if sep and key.strip() == "url" and value.strip():
                return value.strip()
    return None


def repo_name(workdir) -> str:
    """Имя репозитория рабочего каталога задания (S7): из текста .git/config — url remote
    origin, иначе basename верхней папки с .git (для worktree общий каталог находится через
    commondir), иначе "unknown". Git не запускается вовсе, поэтому переменные GIT_* не
    влияют; каждый файл метаданных читается с O_NOFOLLOW и лимитом 64 КБ. Ни URL, ни путь
    цели не записываются — только имя."""
    git_dir = _shared_git_dir(Path(str(workdir) if workdir else "."))
    url = _origin_url(git_dir / "config") if git_dir else None
    if url:
        return safe_repo_name(repo_name_from_url(url))
    return safe_repo_name(git_dir.parent.name if git_dir else "")


def receipt_repo(receipt: dict, workdir) -> str:
    """Метка репозитория задания для хранилища оценок (stats --repo) — один источник и для записи
    run, и для вердикта: поле repo квитанции, куда оно пишется в план запуска, пока копия ещё на
    месте (#663, круг 4: удалённый worktree иначе давал бы «unknown»). Старая квитанция без
    метки — как прежде, по пути копии. Ничего не запускает."""
    label = receipt.get("repo") if isinstance(receipt, dict) else None
    if isinstance(label, str) and REPO_NAME_RE.fullmatch(label):
        return label
    return repo_name(workdir)


class ExcessTokens(Exception):
    pass


def _num(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value > MAX_TOKENS:
        raise ExcessTokens
    return int(value)


def _event_output_tokens(event: dict) -> int | None:
    """Выходные токены события, если оно их несёт, иначе None. Два известных формата:
    pi — turn_end.message.usage (message_end с тем же usage не считаем, чтобы не удвоить),
    opencode — tokens. Выходные токены = output + reasoning; кэш-поля не входят."""
    message = event.get("message")
    usage = message.get("usage") if event.get("type") == "turn_end" and isinstance(message, dict) else None
    tokens = usage if isinstance(usage, dict) else event.get("tokens")
    has_tokens = "tokens" in event or (event.get("type") == "turn_end" and isinstance(message, dict) and "usage" in message)
    if not has_tokens:
        return None
    if not isinstance(tokens, dict):
        raise ExcessTokens
    output = _num(tokens.get("output"))
    reasoning = _num(tokens.get("reasoning", 0))
    if output is None or reasoning is None:
        raise ExcessTokens
    return output + reasoning


STDOUT_LIMIT_BYTES = 50 * 1024 * 1024


def _read_small(path: Path, limit: int):
    # the parent dir too is opened without following a link (review 30.10: a job dir
    # swapped for a link put outside stderr into result.json)
    path = Path(path)
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            raise ValueError("not a small regular file")
        return os.fdopen(fd, "rb"), st.st_size
    except BaseException:
        os.close(fd)
        raise


def stdout_output_tokens(job_dir, *, native=None) -> tuple[int | None, bool]:
    """(выходные токены из stdout.txt задания, дочитан ли файл целиком). Чтение построчно,
    максимум 50 МБ — дальше не читаем и счётчик считаем неполным. Файл открывается с
    O_NOFOLLOW, только обычный файл; битые строки пропускаются. Нет счётчика, симлинк,
    не-файл или ошибка чтения — (None, ...)."""
    if not job_dir:
        return None, False
    tokens, seen, complete = 0, False, True
    excess = False
    try:
        handle, size = _read_small(Path(job_dir) / "stdout.txt", STDOUT_LIMIT_BYTES)
        with handle:
            remaining = size
            oversized = skipped = False
            while remaining:
                raw = handle.readline(min(remaining, 1024 * 1024 + 1))
                if not raw:
                    break
                remaining -= len(raw)
                if oversized or len(raw) > 1024 * 1024:
                    complete = False
                    skipped = skipped if oversized else native is not None and native.skips(raw)
                    oversized = not raw.endswith(b"\n")
                    if native is not None and not skipped:
                        native.stopped = native.partial = True
                    continue
                try:
                    event = native.decode(raw) if native is not None and not native.stopped else json.loads(raw)
                    if not excess and isinstance(event, dict) and (usage := _event_output_tokens(event)) is not None:
                        tokens += usage
                        if tokens > MAX_TOKENS:
                            raise ExcessTokens
                        seen = True
                except (ValueError, RecursionError):
                    continue
                except ExcessTokens:
                    if native is None or native.stopped:
                        return None, False
                    excess = True  # Native usage has different validity rules. Finish that count only.
            if native is not None:
                native.partial |= bool(remaining)
    except (OSError, ValueError):
        if native is not None:
            native.partial = True
        return None, False
    return (None, False) if excess else (tokens if seen else None, complete)


def collect_run_usage(job_dir, argv):
    """One verified stdout pass for the legacy score and the numeric-only receipt."""
    from hw_work_stats import USAGE_VERSION, NativeTurns, native_cli

    native = NativeTurns(cli) if (cli := native_cli(argv)) else None
    reported = stdout_output_tokens(job_dir, native=native)
    if native is None:
        return reported, None
    totals, partial = native.totals()
    return reported, {"version": USAGE_VERSION, "totals": dict(totals), "partial": partial} if totals else None


def record_run(result: dict, workdir, task_type: str | None = None, *, reported_output=None) -> None:
    """Запись kind: run после завершения задания. Только белый список полей; никакие
    answer/prompt/stderr_tail/workdir/session_id/env не пишутся. Сбой не меняет результат
    задания и код выхода: подавленное исключение, одна строка в stderr без деталей."""
    try:
        answer_text = result.get("answer")
        answer_chars = len(answer_text) if isinstance(answer_text, str) else 0
        reported, complete = (stdout_output_tokens(result.get("job_dir"))
                              if reported_output is None else reported_output)
        if not complete:
            tokens, tokens_source = None, None
        elif reported is not None:
            tokens, tokens_source = reported, "reported"
        else:
            tokens, tokens_source = (math.ceil(answer_chars / 4) if answer_chars else 0), "estimated"
        elapsed = result.get("elapsed_s")
        final_type = normalize_task_type(task_type, result.get("mode"))
        kind = result.get("work_kind")
        tokens_per_s = (
            round(tokens / float(elapsed), 2)
            if tokens is not None and isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and elapsed > 0
            else None
        )
        if tokens_per_s is not None and not 0 <= tokens_per_s <= NUMBER_LIMITS["tokens_per_s"][1]:
            tokens_per_s = None
        append_record({
            "ts": time.time(),
            **({"started_at": result["started_at"]} if result.get("started_at") is not None else {}),
            **({"prior_starts": result["prior_starts"]} if result.get("prior_starts") else {}),
            "kind": "run",
            "job_id": result.get("job_id"),
            "task_id": result.get("task_id"),  # аудит П7: сводка stats по задачам
            **({"label": result["label"]} if isinstance(result.get("label"), str) else {}),  # метка — поле, не задача
            "repo": receipt_repo(result, workdir),  # метка из квитанции, у старой — по пути копии
            "agent": result.get("agent"),
            "model": result.get("model_key") or result.get("requested_model"),
            "effort": result.get("effort"),
            # источник уровня (#664): explicit, runner или default; чужое значение не пишется
            **({"effort_source": result["effort_source"]}
               if result.get("effort_source") in ("explicit", "runner", "default") else {}),
            # причина человека (--effort-reason): пустая не пишется и чужую не затирает
            **({"effort_reason": result["effort_reason"]}
               if isinstance(result.get("effort_reason"), str) and result["effort_reason"].strip() else {}),
            "task_type": final_type,
            "work_kind": kind if kind in WORK_KINDS else work_kind_of_type(final_type),
            **({"task_mode": result["mode"]} if result.get("mode") in ("review", "implementation") else {}),
            "status": result.get("status"),
            "reason": result.get("reason"),
            "rc": result.get("rc"),
            "effort_match": result.get("effort_match"),
            "elapsed_s": elapsed,
            "answer_chars": answer_chars,
            "tokens": tokens,
            "tokens_source": tokens_source,
            "tokens_per_s": tokens_per_s,
            # размер преамбулы запуска (#664): из плана, числом; чужой тип не пишется
            **({"preamble_bytes": result["preamble_bytes"]}
               if isinstance(result.get("preamble_bytes"), int)
               and not isinstance(result.get("preamble_bytes"), bool) else {}),
            # смена модели на ходу: итог относится к model (где кончили), здесь — где начали
            **({"switched_from": result["switched_from"]} if isinstance(result.get("switched_from"), str) else {}),
            "school": result.get("school"),  # школа запуска (#665); без неё — «неизвестно»
            "kit": result.get("kit"),  # комплект запуска (#666); без него — «неизвестно»
            **({"rate_limit_1302_concurrent": result["rate_limit_1302_concurrent"]}
               if isinstance(result.get("rate_limit_1302_concurrent"), int) and not isinstance(
                   result.get("rate_limit_1302_concurrent"), bool) else {}),
        })
    except Exception as exc:
        print(f"hw-run warning: оценка задания не записана ({type(exc).__name__})", file=sys.stderr)


def record_refusal(agent: str, model: str, reason: str, task_type: str = "review",
                   work_kind: str | None = None, school: str | None = None,
                   kit: str | None = None) -> None:
    """FAIL-03: отказ confinement при запуске review — запись kind: run со статусом refused
    (та же форма и тот же механизм, что record_run, но без задания, ответа и путей в reason).
    После неё pick_agent_and_effort/suggest не советуют маршрут agent+model для review/check,
    пока не случится успешный прогон (refused_without_success). Явный вид работы сохраняется
    как заявлен (--kind), без него — выводится из типа и режима. Сбой записи не меняет отказ
    запуска: подавленное исключение, одна строка в stderr без деталей."""
    try:
        append_record({
            "ts": time.time(),
            "kind": "run",
            "agent": agent,
            "model": model,
            "task_type": normalize_task_type(task_type, "review"),
            "work_kind": work_kind if work_kind in WORK_KINDS else work_kind_of_type(task_type, "review"),
            "school": school,
            "kit": kit,
            "status": "refused",
            "reason": "".join(ch for ch in (reason or "") if ord(ch) >= 32 and ch != "\x7f")[:256],
        })
    except Exception as exc:
        print(f"hw-run warning: отказ маршрута не записан ({type(exc).__name__})", file=sys.stderr)


def refused_without_success(records: list[dict], agent: str, model: str, task_type: str) -> bool:
    """FAIL-03: у маршрута (agent, model) в review/check последняя запись — отказ confinement
    (status refused) и успешного прогона (status ok) после него не было. Отказы и успехи
    review и check здесь одна история: confinement у них общий. Для code/large всегда False
    — отказ review на implementation не влияет."""
    if task_type not in ("review", "check"):
        return False
    refused_ts, ok_ts = 0.0, 0.0
    for record in records:
        if record.get("kind") != "run" or record.get("agent") != agent or record.get("model") != model:
            continue
        if record.get("task_type") not in ("review", "check"):
            continue
        ts = record.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            continue
        if record.get("status") == "refused":
            refused_ts = max(refused_ts, ts)
        elif record.get("status") == "ok":
            ok_ts = max(ok_ts, ts)
    return refused_ts > ok_ts


# Окно исключения агента после сбоя входа (auth) без успешного запуска (инцидент 14.12):
# логин принадлежит программе агента, поэтому модель и тип задачи не важны; исключение
# само истекает, успешный прогон снимает его сразу, а явный --agent запуск не блокирует.
AUTH_EXCLUSION_S = 12 * 3600

_ALIASES_CACHE: dict[str, dict[str, str]] = {}


def _auth_aliases() -> dict[str, str]:
    """hw_run_aliases ростера для факта сбоя входа: сбой принадлежит программе агента, а
    имя в записи может быть устаревшим алиасом (pi → glm-pi). Кэш по содержимому файла;
    нечитаемый ростер — пустой словарь: проверка деградирует до сравнения имён без
    алиасов, как до инцидента 14.12, но не падает."""
    try:
        text = roster_path().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    cached = _ALIASES_CACHE.get(text)
    if cached is None:
        try:
            data = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            return {}
        aliases = data.get("hw_run_aliases") if isinstance(data, dict) else None
        cached = ({str(key): str(target) for key, target in aliases.items()
                   if isinstance(key, str) and isinstance(target, str)}
                  if isinstance(aliases, dict) else {})
        _ALIASES_CACHE.clear()
        _ALIASES_CACHE[text] = cached
    return cached


def auth_agent_names(agent: str) -> frozenset[str]:
    """Все имена агента для факта сбоя входа: сам id, канонический id (hw_run_aliases)
    и каждый алиас, ведущий к тому же каноническому id. Ключ факта — канонический id:
    устаревшее имя записи или кандидата не обходит исключение."""
    aliases = _auth_aliases()
    target = aliases.get(agent, agent)
    return frozenset({agent, target, *(alias for alias, tgt in aliases.items() if tgt == target)})


def auth_failed_without_success(records: list[dict], agent: str, now: float) -> bool:
    """У агента последняя запись со сбоем входа (status failed, reason auth, любая модель
    и тип задачи) новее его последнего успешного прогона (status ok) и не старше
    AUTH_EXCLUSION_S относительно now. Имя агента разрешается по алиасам ростера
    (auth_agent_names): запись под устаревшим алиасом — запись того же агента, и наоборот.
    Используется только подсказкой/авто-подбором (auth_excluded): прямой запуск с явным
    --agent это правило не трогает."""
    names = auth_agent_names(agent)
    failed_ts, ok_ts = 0.0, 0.0
    for record in records:
        if record.get("kind") != "run" or record.get("agent") not in names:
            continue
        ts = record.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            continue
        if record.get("status") == "failed" and record.get("reason") == "auth":
            failed_ts = max(failed_ts, ts)
        elif record.get("status") == "ok":
            ok_ts = max(ok_ts, ts)
    return failed_ts > ok_ts and now - failed_ts <= AUTH_EXCLUSION_S


# Автовыборы: suggest/auto и speed → pick_agent_and_effort; suggest_bundle → suggest;
# review-pick → pick_reviewer; advise → pick_advisor; monthly/live-limit → _fallback_plan;
# premature_finish → _premature_ladder_plan; 1302 → _rate_limit_1302_replacement_plan.
# Night использует явно заданный worker_agent; повторы той же связки не выбирают нового агента.
# Auth всегда получает сырой read_records, отдельно от фильтра статистики calc_records.
# Вне этого правила: автоматический выбор агента в orchestration/jev (--worker auto в
# menu/dispatch и reviewer auto в choose_reviewer_verdict) берёт кандидатов из ростера без
# этой проверки (Jev выведен из эксплуатации и заново не включается — его код не меняется).
def auth_excluded(agent: str, records: list[dict] | None, now: float) -> bool:
    """Исключение агента после сбоя входа — единая точка для ВСЕХ автоматических выборов
    (pick_agent_and_effort, месячная замена _fallback_plan в hw_run, лестница
    premature_finish, review-pick): один и тот же факт «сбоя входа без успеха» с
    разрешением алиасов (auth_agent_names). records None — агент не исключён: явный
    выбор без журнала правилом не блокируется. Явный `--agent NAME` остаётся разрешён —
    отсекаются только автоматические маршруты."""
    return records is not None and auth_failed_without_success(records, agent, now)


CATALOG_GONE = "модели нет в свежем каталоге программы; явный --agent разрешён"


def catalog_gone(cli, provider, ids, now: float) -> bool:
    """Модель пропала у провайдера: программа прочитала свой каталог без ошибки, он свежий, и ни
    одного из ids в нём нет. Как auth_excluded — только для автоматических выборов. Каталога нет,
    он старый, с ошибкой или пуст — False: незнание не повод отсекать маршрут."""
    import hw_run

    state = hw_run.model_registry().discovered()[0]
    if state is None or not isinstance(cli, str) or state.error(cli) is not None:
        return False
    catalog = state.catalog(cli, now)
    names = {name for mid in ids if isinstance(mid, str) for name in (mid, f"{provider}/{mid}")}
    return bool(catalog) and bool(names) and names.isdisjoint(catalog)


def entry_catalog_gone(entry: dict, model, task_type: str, now: float, launch_id=None) -> bool:
    """catalog_gone для имени, которое запуск и отдаст программе (как в hw_run._resolve_plan): у agy и
    cursor-agent это имя выбранного уровня усилия, у остальных — id модели. Живой соседний уровень
    пропавшую модель не спасает. launch_id(entry, model) — имя из плана вызывающего, если уровень
    выбирает он, а не подбор; None от него — плана нет, причину назовёт сам запуск."""
    import hw_run

    block = entry.get("hw_run") or {}
    if launch_id is not None:
        name = launch_id(entry, model)
        return name is not None and catalog_gone(block.get("cli"), block.get("provider"), (name,), now)
    spec = (block.get("models") or {}).get(model) or {}
    name = spec.get("id", model)
    if block.get("cli") in hw_run.model_registry().LEVELED_RUNTIMES:
        name = (spec.get("efforts") or {}).get(_entry_effort(entry, model, task_type)) or name
    return catalog_gone(block.get("cli"), block.get("provider"), (name,), now)


def _entry_effort(entry: dict, model, task_type: str) -> str | None:
    """Уровень усилия автоматического выбора для модели записи; None — уровней нет."""
    spec = entry["hw_run"]["models"].get(model) or {}
    efforts = spec.get("efforts") or {}
    if task_type in ("code", "large", "review"):
        # Тот же выбор, что у запуска (_resolve_plan): у agy и hermes умолчание ростера сильнее общего
        # правила; иначе ревью — medium, если он есть, остальное — #664.
        roster_default = spec.get("default_effort")
        if entry["hw_run"].get("cli") in ("agy", "hermes") and isinstance(roster_default, str) \
                and roster_default in efforts:
            return roster_default
        return _default_effort(efforts, "review" if task_type == "review" else None)[0]
    order = _effort_order()
    levels = [level for level in order if level in efforts and level not in ("max", "ultra")]
    return levels[0] if levels else None


# --- конфиг scoring из roster.yaml ----------------------------------------------------------------

def roster_path() -> Path:
    import hw_run  # лениво: циклического импорта нет, путь — того же чекаута

    return Path(os.environ.get("HW_RUN_ROSTER", hw_run.DEFAULT_ROSTER))


def _number(block: dict, key: str, default, low_ok: bool, high: float | None) -> float | int:
    value = block.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScoresError(f"scoring.{key} должен быть числом")
    value = float(value)
    if value < (0 if low_ok else 1) or (high is not None and value > high):
        raise ScoresError(f"scoring.{key} вне допустимого диапазона")
    return value


def _expand_roster(data: dict) -> dict:
    import hw_run
    try:
        return hw_run.model_registry().expand_roster(data)
    except hw_run.model_registry().RegistryError as exc:
        raise ScoresError("реестр семейств не читается") from exc


def _load_fallback(data: dict, block: dict, warn) -> dict:
    import hw_run

    fallback = block.get("fallback") or {}
    if not isinstance(fallback, dict):
        raise ScoresError("scoring.fallback должен быть словарём «тип: [агенты]»")
    entries = {e["id"]: e for e in data.get("models") or [] if isinstance(e, dict)}
    result = {}
    for kind, names in fallback.items():
        if kind not in TASK_TYPES or not isinstance(names, list):
            warn("scoring.fallback: неизвестный тип или неверный список — пропущен")
            continue
        picked = []
        for name in names:
            agent, _, model = name.partition(":") if isinstance(name, str) else ("", "", "")
            entry = entries.get(agent) or {}
            recipe = entry.get("hw_run") or {}
            key = model or recipe.get("default_model")
            if (hw_run.SAFE_ID_RE.fullmatch(agent) and _known_recipe_key(recipe, key)):
                picked.append(name)
            elif not model and "family" in recipe:
                raise ScoresError(f"scoring.fallback[{kind}]: у агента семейства нет допустимой модели по умолчанию")
            else:
                warn("scoring.fallback: неизвестный агент или модель — пропущены")
        result[kind] = picked
    return result


def _is_family_ref(value) -> bool:
    # любая строка со словом family: считается ссылкой и проходит точную проверку формы:
    # ' family:terra@pi' (пробел) или 'Family:...' не превращаются в обычный ключ с пропуском
    return isinstance(value, str) and "family:" in value.lower()


def _known_recipe_key(recipe: dict, key) -> bool:
    import hw_run

    models = recipe.get("models")
    return (isinstance(key, str) and hw_run.NATIVE_TOKEN_RE.fullmatch(key) is not None
            and isinstance(models, dict) and key in models)


def _scoring_model(value, field: str):
    if not _is_family_ref(value):
        return value
    import hw_run

    match = re.fullmatch(r"family:([a-z0-9-]+)@([a-z0-9-]+)", value)
    if match is None:
        raise ScoresError(f"{field}: неверный формат ссылки, нужен family:<семейство>@<программа>")
    family, cli = match.groups()
    registry = hw_run.model_registry()
    try:
        recipe = registry.family_block({"family": family, "cli": cli})
    except registry.RegistryError as exc:
        raise ScoresError(f"{field}: неизвестное семейство или программа без подходящего рецепта") from exc
    key = recipe.get("default_model")
    if not _known_recipe_key(recipe, key):
        raise ScoresError(f"{field}: в рецепте нет допустимого ключа модели по умолчанию")
    return key


def _load_target_shares(block: dict) -> dict[str, float]:
    targets = block.get("target_shares") or {}
    if not isinstance(targets, dict):
        raise ScoresError("scoring.target_shares должен быть словарём «модель: доля»")
    shares: dict[str, float] = {}
    for model, share in targets.items():
        if not isinstance(model, str) or isinstance(share, bool) or not isinstance(share, (int, float)):
            raise ScoresError("scoring.target_shares: ключи и доли должны быть строкой и числом")
        if not 0 <= float(share) <= 1:
            raise ScoresError(f"scoring.target_shares: доля {model} вне 0..1")
        key = _scoring_model(model, "scoring.target_shares")
        if key in shares:
            raise ScoresError("scoring.target_shares: повтор ключа модели после раскрытия ссылок")
        shares[key] = float(share)
    if sum(shares.values()) > 1 + 1e-9:
        raise ScoresError("scoring.target_shares: сумма долей больше 1")
    return shares


def _load_ladder(data: dict, block: dict, warn) -> dict[str, list[str]]:
    known = {
        key
        for entry in data.get("models") or []
        for key in ((entry.get("hw_run") or {}).get("models") or {})
    }
    ladder_block = block.get("ladder") or {}
    if not isinstance(ladder_block, dict):
        raise ScoresError("scoring.ladder должен быть словарём «тип: [модели]»")
    ladder: dict[str, list[str]] = {}
    for kind, names in ladder_block.items():
        field = f"scoring.ladder[{kind}]"
        if names is not None and not isinstance(names, list):
            raise ScoresError(f"{field}: нужен список моделей")
        if kind not in TASK_TYPES:
            if any(_is_family_ref(name) for name in names or []):
                raise ScoresError(f"{field}: неизвестный тип задачи для ссылки на семейство")
            warn(f"scoring.ladder: неизвестный тип {kind} — пропущен")
            continue
        picked: list[str] = []
        for name in names or []:
            key = _scoring_model(name, field)
            if key in known:
                picked.append(key)
            elif _is_family_ref(name):
                raise ScoresError(f"{field}: ключ модели из рецепта семейства не найден: его нет в roster")
            else:
                warn(f"{field}: модели {name} нет в roster — пропущена")
        ladder[kind] = picked
    return ladder


def load_scoring(path: str | Path | None = None, warn=print) -> dict:
    """Раскрывает ссылки на семейства. Неизвестные обычные ключи лестницы пропускает с предупреждением."""
    data = _expand_roster(yaml.safe_load(Path(path or roster_path()).read_text(encoding="utf-8")) or {})
    block = data.get("scoring")
    if not isinstance(block, dict):
        raise ScoresError("в roster.yaml нет блока scoring — настройки оценки не заданы")
    return {
        "min_samples": int(_number(block, "min_samples", DEFAULT_SCORING["min_samples"], False, None)),
        "threshold": float(_number(block, "threshold", DEFAULT_SCORING["threshold"], True, 1.0)),
        "half_life_days": float(_number(block, "half_life_days", DEFAULT_SCORING["half_life_days"], False, None)),
        "quality_threshold": float(_number(block, "quality_threshold", DEFAULT_SCORING["quality_threshold"], True, 1.0)),
        "speed_min_samples": int(_number(block, "speed_min_samples", DEFAULT_SCORING["speed_min_samples"], False, None)),
        "speed_weight": float(_number(block, "speed_weight", DEFAULT_SCORING["speed_weight"], True, 1.0)),
        "rework_margin": float(_number(block, "rework_margin", DEFAULT_SCORING["rework_margin"], True, None)),
        "target_shares": _load_target_shares(block),
        "ladder": _load_ladder(data, block, warn),
        "fallback": _load_fallback(data, block, warn),
        "council_hold_days": int(_number(block, "council_hold_days",
                                         DEFAULT_SCORING["council_hold_days"], False, None)),
        "promote_margin": float(_number(block, "promote_margin",
                                        DEFAULT_SCORING["promote_margin"], True, 1.0)),
    }


# --- оценки ---------------------------------------------------------------------------------------


def record_value(record: dict) -> float | None:
    """Вклад записи: успех — run.status ok и effort_match не false; вердикт accept = 1,
    return = 0; пометка владельца good = 1, bad = 0."""
    if record.get("kind") == "verdict":
        if record.get("source") == "pr_sequence":
            return None
        owner = record.get("owner")
        if owner == "good":
            return 1.0
        if owner == "bad":
            return 0.0
        return 1.0 if record.get("verdict") == "accept" else 0.0
    if record.get("kind") == "run":
        ok = record.get("status") == "ok" and record.get("effort_match") is not False
        return 1.0 if ok else 0.0
    return None


def record_weight(record: dict, now: float, half_life_days: float) -> float:
    """Вес свежести 0.5^(возраст/half_life); будущее время (перекос часов) не поднимает вес.
    Пометка владельца весит ×2 остальных — мнение человека дороже прогона (docs/HW_RUN_SCORES.md)."""
    age_days = max(0.0, (now - float(record["ts"])) / 86400)
    weight = 0.5 ** (age_days / half_life_days)
    return weight * 2 if record.get("kind") == "verdict" and record.get("owner") in ("good", "bad") else weight


def key_score(records: list[dict], half_life_days: float, min_samples: int, now: float | None = None) -> tuple[float | None, int]:
    """(оценка, n) одного ключа: взвешенная по свежести доля успехов. Записей меньше
    min_samples — «мало данных»: оценка не выдаётся, возвращается None."""
    now = time.time() if now is None else now
    samples = [(v, record_weight(r, now, half_life_days)) for r in records if (v := record_value(r)) is not None]
    total_weight = sum(w for _, w in samples)
    if len(samples) < min_samples or total_weight <= 0:
        return None, len(samples)
    return sum(v * w for v, w in samples) / total_weight, len(samples)


def record_key(record: dict) -> tuple:
    return tuple(record.get(field) for field in ("agent", "model", "effort", "task_type"))


def key_str(key: tuple) -> str:
    return "/".join("-" if part is None else str(part) for part in key)


def _visible(value) -> str:
    """Защита глубины при выводе stats (S1): управляющие символы экранируются repr-подобно;
    в хранилище их быть не должно (читатель такие записи пропускает), но и вывод не верит."""
    return ascii(value)[1:-1] if isinstance(value, str) else str(value)


def chain_iterations(verdicts: list[dict]) -> dict[tuple, list[int]]:
    """Итерации до ПРИНЯТО по цепочкам (C6): общий chain, иначе отдельное задание. Цепочка
    закрыта, когда есть accept: итерации = возвраты + принятая попытка; итог относится к
    связке, которая дала accept, — при эскалации возвраты остаются на своих связках.
    Открытые цепочки не считаются."""
    groups: dict = {}
    for record in verdicts:
        groups.setdefault(record.get("chain") or record.get("job_id"), []).append(record)
    result: dict[tuple, list[int]] = {}
    for items in groups.values():
        if not any(r.get("verdict") == "accept" for r in items):
            continue
        iterations = sum(1 for r in items if r.get("verdict") == "return") + 1
        accepted = next(r for r in items if r.get("verdict") == "accept")
        result.setdefault(record_key(accepted), []).append(iterations)
    return result


def percentile_nearest_rank(values: list[float], q: float) -> float | None:
    """Перцентиль по ближайшему рангу: отсортировать, взять элемент ceil(q*n)-1."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def _job_outcome(job_id: str, records: list[dict]) -> dict | None:
    """Исход задания — его единственный вердикт по очерёдности решения круга
    (_round_verdict): effective_verdict (ревью или ручной score), иначе последняя запись
    pr_merge — свёртка со слитым PR считается принятием. Новых правил очерёдности нет.
    id вне SAFE_ID_RE читает только журнал: из такого id путь файла решения не
    собирается (S1)."""
    import hw_run  # лениво: SAFE_ID_RE живёт в hw_run, hw_scores его не импортирует

    if hw_run.SAFE_ID_RE.fullmatch(job_id):
        return _round_verdict(job_id, records)
    decision = _legacy_verdict_record(job_id, records)
    if decision is not None:
        return decision
    found = None
    for record in records:
        if (record.get("kind") == "verdict" and record.get("job_id") == job_id
                and record.get("source") == PR_SOURCE):
            found = record
    return found


def unreadable_jobs(records: list[dict]) -> set[str]:
    """Задания с нечитаемым файлом решения (#754, круг 2): файл есть, а читается с ошибкой —
    ровно тот случай, когда effective_verdict бросает ScoresError. Определяются один раз
    по всем записям журнала; дальше их записи отфильтровываются до всех расчётов — задания
    не влияют ни на цену (попытки, принятия, вес и время цепочки), ни на качество. Файл
    читается один раз на задание; id вне SAFE_ID_RE пути не строит (S1) и нечитаемым не
    бывает: у него решение ищется только по журналу."""
    import hw_run  # лениво: SAFE_ID_RE живёт в hw_run, hw_scores его не импортирует

    jobs = {r["job_id"] for r in records if r.get("kind") in ("run", "verdict")
            and isinstance(r.get("job_id"), str) and hw_run.SAFE_ID_RE.fullmatch(r["job_id"])}
    bad: set[str] = set()
    for job_id in sorted(jobs):
        path = decision_path(job_id)
        if not _decision_path_present(path):
            continue
        try:
            _read_decision_file(path)
        except (OSError, ValueError, RecursionError):
            bad.add(job_id)
    return bad


def _drop_unreadable(records: list[dict], unreadable: set[str]) -> list[dict]:
    """Записи заданий с нечитаемым решением — долой до всех расчётов (#754): исход такого
    задания неизвестен, ни одна формула его не видит. Журнал не переписывается."""
    return [r for r in records if r.get("job_id") not in unreadable]


def calc_records(records: list[dict] | None = None) -> tuple[list[dict], set[str]]:
    """Единая точка входа расчётов в записи журнала (#754, круг 3): records=None читает
    хранилище (read_records), задания с нечитаемым файлом решения определяются один раз
    (unreadable_jobs: любой сбой чтения или разбора — OSError, ValueError, RecursionError)
    и их записи отфильтровываются. Каждый расчёт (цена, качество, подсказки, выбор
    ревьюера, сводки) получает записи только через эту функцию — нечитаемое задание
    исчезает для всех потребителей сразу. Второе значение — сами нечитаемые задания,
    чтобы подсказка назвала их число. Прямой read_records без фильтра остаётся у записи
    и прямых проверок журнала (append_record/skip_if, score, reconcile, советы):
    «запись уже есть» и состояние хранилища решает сам журнал, а не расчёт."""
    if records is None:
        records = read_records()
    unreadable = unreadable_jobs(records)
    return _drop_unreadable(records, unreadable), unreadable


def attempts_per_accepted(records: list[dict], half_life_days: float, min_samples: int,
                          now: float | None = None) -> tuple[dict[tuple, float | None], set[str]]:
    """Попыток на ПРИНЯТЫЙ результат по ключу — цена принятого, а не только качество
    (решение владельца 04.12.2026). Единица учёта — задание (круг 3, двойной учёт):
    записи run и verdict группируются по job_id, и задание попадает ровно в одну
    цепочку и даёт ровно один исход. Цепочка задания — chain любого его вердикта
    (два разных chain у одного задания — оно двусмысленно: исключается и считается
    неизвестным), без chain — само задание; pr_sequence не считается. Ключ участвует
    в цепочке вердиктом или прогоном её заданий. Попытка — задание ключа в цепочке:
    вердикт (accept или return, включая вердикт по сбойному прогону) или прогон
    задания цепочки, сбойный включительно. Исход задания — его единственный вердикт
    по очерёдности решения круга (_job_outcome: ревью или ручной score, иначе
    последняя свёртка pr_merge — «влито» считается принятием). Прогоны заданий без
    вердиктов task_id привязывает в одну цепочку задачи — ближайшего предшествующего
    вердикта, раньше всех — первого после, поэтому вердикты одной задачи без общего
    chain (например --reviews, #663) попыток друг другу не удваивают. Отказы маршрута
    (запись без job_id) в цепочку не попадают. Принятие — одна принятая цепочка
    считается один раз, кто бы ни дал accept; цепочка без accept добавляет попытки
    и не добавляет принятий. Вес цепочки — свежесть её последнего вердикта
    (0.5^(возраст/период), как у key_score; пометки владельца ×2 нет — это история
    задачи, не мнение). Цепочек меньше min_samples или принятых нет — None: цена
    неизвестна, никогда 0 (docs/HW_RUN_SCORES.md, «Цена принятого результата»).
    Второе значение — задания с нечитаемым файлом решения (#754): исход такого задания
    неизвестен — его записи отфильтрованы единой точкой входа (calc_records, круг 3),
    задание не влияет на цену ни попыткой и принятием, ни весом и временем цепочки;
    цена остального считается; suggest называет их число в причине. Поиск исхода идёт
    по срезу записей задания, не по всему журналу: журнал иначе проходится заново на
    каждое задание."""
    now = time.time() if now is None else now
    records, unreadable = calc_records(records)  # (#754) единая точка фильтра нечитаемых

    def stamp(record: dict) -> float | None:
        ts = record.get("ts")
        return float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None

    verdicts = [r for r in records
                if r.get("kind") == "verdict" and r.get("source") != "pr_sequence"]
    runs = [r for r in records if r.get("kind") == "run" and r.get("work_kind") != "council"]
    job_verdicts: dict[str, list[dict]] = {}  # задание → его вердикты (pr_sequence выше исключён)
    for record in verdicts:
        if isinstance(record.get("job_id"), str):
            job_verdicts.setdefault(record["job_id"], []).append(record)
    job_runs: dict[str, list[dict]] = {}  # задание → его прогоны
    run_of_job: dict[str, dict] = {}
    runs_of_task: dict[str, list[dict]] = {}
    for record in runs:
        job_id = record.get("job_id")
        if isinstance(job_id, str):
            job_runs.setdefault(job_id, []).append(record)
            run_of_job.setdefault(job_id, record)
        task = record.get("task_id")
        if isinstance(task, str) and task:
            runs_of_task.setdefault(task, []).append(record)
    chain_of: dict[str, str] = {}  # задание → его единственная цепочка
    for job_id, items in job_verdicts.items():
        chains = {record.get("chain") for record in items if record.get("chain")}
        if len(chains) > 1:
            continue  # два разных chain: задание двусмысленно — исключается, исход неизвестен
        chain_of[job_id] = next(iter(chains)) if chains else job_id
    outcome: dict[str, dict | None] = {}
    for job_id in chain_of:  # срез задания: поиски _job_outcome и так отбирают по job_id
        outcome[job_id] = _job_outcome(job_id, job_verdicts.get(job_id, []) + job_runs.get(job_id, []))
    verdicts_of_task: dict[str, list[tuple[dict, str]]] = {}  # задача → (вердикт, задание)
    for job_id, items in job_verdicts.items():
        if job_id not in chain_of:
            continue  # вердикт двусмысленного задания якорем задачи быть не может
        run = run_of_job.get(job_id)
        task = run.get("task_id") if isinstance(run, dict) else None
        if isinstance(task, str) and task:
            verdicts_of_task.setdefault(task, []).extend((record, job_id) for record in items)
    loose: dict[str, set[str]] = {}  # цепочка → задания без вердиктов, попытки задачи ровно одной цепочки
    attached: set[str] = set()
    for task, task_verdicts in verdicts_of_task.items():
        ordered = sorted((item for item in task_verdicts if stamp(item[0]) is not None),
                         key=lambda item: stamp(item[0]))
        if not ordered:
            continue  # времени нет ни у одного вердикта — цепочки без веса, вешать не на что
        for record in runs_of_task.get(task, ()):  # попытки без вердикта (сбой, повтор)
            job_id = record.get("job_id")
            if not isinstance(job_id, str) or job_id in job_verdicts or job_id in attached:
                continue  # оценённое задание уже в цепочке своего вердикта; без job_id — не задание
            before = [item for item in ordered if stamp(item[0]) <= (stamp(record) or 0.0)]
            anchor = before[-1] if before else ordered[0]
            loose.setdefault(chain_of[anchor[1]], set()).add(job_id)
            attached.add(job_id)  # задание без вердикта — ровно в одну цепочку (круг 3)
    chain_jobs: dict[str, set[str]] = {}  # цепочка → её задания
    chain_verdicts: dict[str, list[dict]] = {}  # цепочка → вердикты её заданий
    for job_id, chain in chain_of.items():
        chain_jobs.setdefault(chain, set()).add(job_id)
        chain_verdicts.setdefault(chain, []).extend(job_verdicts[job_id])
    totals: dict[tuple, list] = {}  # ключ → [взвеш. попытки, взвеш. принятия, цепочки]
    for chain_id, jobs in chain_jobs.items():
        stamps = [ts for r in chain_verdicts[chain_id] if (ts := stamp(r)) is not None]
        if not stamps:
            continue  # битое время: цепочка без веса в цену не идёт
        weight = 0.5 ** (max(0.0, (now - max(stamps)) / 86_400) / half_life_days)
        # принятие — исход задания, а не любой его вердикт (круг 3)
        accepted = any(outcome[job] is not None and outcome[job].get("verdict") == "accept"
                       for job in jobs)
        jobs_by_key: dict[tuple, set] = {}
        for job in jobs:  # попытка — задание; ключ — вердиктом или прогоном её заданий
            for record in job_verdicts[job] + list(job_runs.get(job, ())):
                jobs_by_key.setdefault(record_key(record), set()).add(job)
        for job in loose.get(chain_id, ()):  # попытки без вердикта — по задаче цепочки
            for record in job_runs.get(job, ()):
                jobs_by_key.setdefault(record_key(record), set()).add(job)
        for key, job_ids in jobs_by_key.items():
            row = totals.setdefault(key, [0.0, 0.0, 0])
            row[0] += len(job_ids) * weight
            row[1] += weight if accepted else 0.0
            row[2] += 1
    return ({key: (None if n < min_samples or accepts <= 0 else attempts / accepts)
             for key, (attempts, accepts, n) in totals.items()}, unreadable)


def _fix_run(record: dict) -> bool:
    """Задание-правка (вердикта к нему пока нет) — по режиму квитанции в записи run: task_mode
    implementation. Тип задаётся флагом и бывает check у ревью, поэтому по типу не считать
    (#663, находка 5). У записей без режима (до #663, отказы маршрута) режим неизвестен: ни в
    правки, ни в ревью не попадают, каким бы ни был тип (круг 3: check исключал и правки).
    Режим старых записей stats берёт из request.json задания (_with_receipt_modes)."""
    return record.get("task_mode") == "implementation"


def _with_receipt_modes(records: list[dict]) -> list[dict]:
    """Записи run без task_mode (до #663) — с режимом из request.json папки задания (#663, круг 4):
    квитанции или папки нет, в ней нет режима — «неизвестно» (поля нет): в счётчик правок без
    вердикта такая запись не входит. Журнал не переписывается — только возвращаемый список.
    Ничего не запускает; сбой чтения одной квитанции — «неизвестно» у неё одной."""
    import hw_run  # лениво: корень заданий — hw-run

    try:
        root = hw_run.jobs_root()
    except (OSError, ValueError):
        return records
    modes: dict[str, str | None] = {}
    for record in records:
        if record.get("kind") != "run" or record.get("task_mode") is not None:
            continue
        job_id = record.get("job_id")
        if not isinstance(job_id, str) or not hw_run.SAFE_ID_RE.fullmatch(job_id):
            continue
        if job_id not in modes:
            modes[job_id] = _job_receipts(root / job_id)[1].get("task_mode")  # только request.json
        mode = modes[job_id]
        if mode in ("review", "implementation"):
            record["task_mode"] = mode
    return records



def _round_verdict(job_id: str, records: list[dict]) -> dict | None:
    """Решение круга для качества совета (#672, Q33): effective_verdict (#663: ревью или ручной
    score), иначе последняя запись pr_merge задания — свёртка с PR считается принятием, как в
    оценке связки. pr_sequence решением не бывает. Битый файл решения — ScoresError, как у stats."""
    decision = effective_verdict(job_id, records)
    if decision is not None:
        return decision
    found = None
    for record in records:
        if (record.get("kind") == "verdict" and record.get("job_id") == job_id
                and record.get("source") == PR_SOURCE):
            found = record
    return found


COUNCIL_STATES = {"early": "рано", "accepted": "принято", "returned": "возврат",
                  "no_verdicts": "нет вердиктов", "revoked": "отменено"}


def _council_section(records: list[dict], hold_days: int, now: float, verdict_of) -> dict | None:
    """Разрез «советы» (#672): составы, участники и сами советы со состояниями. Лениво и без
    записи: связанная работа — run-записи правок (task_mode implementation, #663) задач совета,
    начавшиеся в окне [совет, следующий совет с пересекающимися задачами); решение круга —
    verdict_of; состояние: отменено > рано > по задачам последнее решение круга (возврат у
    любой задачи — возврат совета). None — советов нет."""
    councils = sorted((r for r in records if r.get("kind") == "council"), key=lambda r: r["ts"])
    if not councils:
        return None
    hold_days = max(1, int(hold_days))
    revoked = {}
    for record in records:
        if record.get("kind") == "council_revoked" and isinstance(record.get("council_id"), str):
            revoked[record["council_id"]] = record
    runs = [r for r in records if r.get("kind") == "run" and r.get("task_mode") == "implementation"
            and isinstance(r.get("task_id"), str) and isinstance(r.get("job_id"), str)]
    try:
        costs = {entry.get("id"): entry.get("cost") for entry in _roster_entries()}
    except ScoresError:
        costs = {}  # roster недоступен — стоимость «-», состояние советов не меняется
    members_of: dict[str, list] = {}
    items = []
    for index, council in enumerate(councils):
        members = [m for m in council.get("members") or [] if isinstance(m, dict)]
        members_of[council["council_id"]] = members
        tasks = set(council.get("task_ids") or [])
        window_end = math.inf
        for later in councils[index + 1:]:
            if tasks.intersection(later.get("task_ids") or []):
                window_end = float(later["ts"])
                break
        by_task: dict[str, list[tuple[float, str | None]]] = {}
        jobs = accepts = returns_count = waiting = 0
        for run in runs:
            if run["task_id"] not in tasks:
                continue
            start = _job_epoch(run["job_id"])
            if start is None and isinstance(run.get("ts"), (int, float)):
                start = float(run["ts"])  # имя не разбирается — по ts run-записи (Q26)
            if start is None or not float(council["ts"]) <= start < window_end:
                continue
            jobs += 1
            decision = verdict_of(run["job_id"])
            word = decision.get("verdict") if isinstance(decision, dict) else None
            if word == "accept":
                accepts += 1
            elif word == "return":
                returns_count += 1
            else:
                word, waiting = None, waiting + 1
            by_task.setdefault(run["task_id"], []).append((start, word))
        task_states = []
        for rounds in by_task.values():
            rounds.sort(key=lambda item: item[0])
            words = [w for _, w in rounds if w]
            task_states.append(words[-1] if words else None)
        cid = council["council_id"]
        if cid in revoked:
            state = "revoked"
        elif float(council["ts"]) + hold_days * 86_400 > now:
            state = "early"
        elif "return" in task_states:
            state = "returned"
        elif "accept" in task_states:
            state = "accepted"
        else:
            state = "no_verdicts"
        tokens = [m.get("tokens") for m in members] + [council.get("chairman_tokens")]
        known = [float(v) for v in tokens if isinstance(v, (int, float)) and not isinstance(v, bool)]
        items.append({
            "council_id": cid,
            "ts": council["ts"],
            "task_ids": council.get("task_ids"),
            "composition": "+".join(sorted(f"{m['agent']}/{m['model']}" for m in members)),
            "elapsed_s": council.get("elapsed_s"),
            "tokens": round(sum(known)) if known else None,  # участники + председатель
            "tokens_partial": len(known) < len(tokens),      # у кого-то токены неизвестны
            "state": state,
            "revoked_ts": revoked[cid].get("ts") if cid in revoked else None,
            "related": {"jobs": jobs, "accepts": accepts, "returns": returns_count, "waiting": waiting},
        })
    items.sort(key=lambda item: -float(item["ts"]))  # новые выше

    def mean(values) -> float | None:
        return round(sum(values) / len(values), 2) if values else None

    def median_of(rows, field) -> float | None:
        values = sorted(float(row[field]) for row in rows if isinstance(row.get(field), (int, float))
                        and not isinstance(row.get(field), bool))
        return round(median(values), 2) if values else None

    active = [item for item in items if item["state"] != "revoked"]  # отменённые — только в items/states
    by_composition: dict[str, list[dict]] = {}
    for item in active:
        by_composition.setdefault(item["composition"], []).append(item)
    compositions = []
    for name, rows in sorted(by_composition.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        group_grades = [m["grade"] for row in rows for m in members_of[row["council_id"]]
                        if isinstance(m.get("grade"), (int, float)) and not isinstance(m.get("grade"), bool)]
        token_rows = [row["tokens"] for row in rows if row["tokens"] is not None]
        compositions.append({
            "composition": name,
            "members": name.split("+"),
            "n": len(rows),
            "median_elapsed_s": median_of(rows, "elapsed_s"),
            "sum_tokens": round(sum(token_rows)) if token_rows else None,
            "median_tokens": median_of([{"tokens": v} for v in token_rows], "tokens"),
            "tokens_partial": any(row["tokens_partial"] for row in rows),
            "mean_grade": mean(group_grades),
            "states": dict(sorted(Counter(row["state"] for row in rows).items())),
        })
    by_member: dict[tuple, list] = {}
    for item in active:
        for member in members_of[item["council_id"]]:
            by_member.setdefault((member.get("agent"), member.get("model"), member.get("effort")), []).append(member)
    member_rows = []
    for (agent, model, effort), rows in sorted(by_member.items(), key=lambda kv: (-len(kv[1]), tuple((v is None, str(v or "")) for v in kv[0]))):  # None рядом со строкой не роняет stats
        grades = [row["grade"] for row in rows if isinstance(row.get("grade"), (int, float))
                  and not isinstance(row.get("grade"), bool)]
        member_rows.append({
            "agent": agent, "model": model, "effort": effort,
            "cost": costs.get(agent),  # стоимость — models[].cost на момент чтения
            "n": len(rows),
            "median_elapsed_s": median_of(rows, "elapsed_s"),
            "median_tokens": median_of(rows, "tokens"),
            "mean_grade": mean(grades),
        })
    return {"hold_days": hold_days, "n": len(items),
            "states": dict(sorted(Counter(item["state"] for item in items).items())),
            "by_composition": compositions, "by_member": member_rows, "items": items}


def compute_stats(records: list[dict], scoring: dict, repo: str | None = None, now: float | None = None,
                  days: int = 30, verdict_of=None) -> dict:
    """Таблица связок, доли запусков и счётчик заданий без вердикта. Оценка, доля ПРИНЯТО и
    итерации — по всему хранилищу с весом свежести; «без вердикта» (столбец и счётчик) — за окно
    days, как сводка задач stats: старые открытые вопросы не висят в счётчике (#663, круг 3).
    verdict_of — резолвер «решение круга» для качества советов (#672): по умолчанию
    _round_verdict; тесты подставляют словарь. Советы — отдельный разрез councils.
    Задания с нечитаемым файлом решения (#754) исключены до всех расчётов: ни падения,
    ни вклада их записей в строки и счётчики."""
    now = time.time() if now is None else now
    records, _ = calc_records(records)  # (#754) единая точка фильтра нечитаемых
    cutoff = now - max(1, int(days)) * 86_400

    def in_window(record: dict) -> bool:
        ts = record.get("ts")
        return isinstance(ts, (int, float)) and not isinstance(ts, bool) and cutoff <= ts <= now

    if repo:
        records = [r for r in records if _short_repo(r.get("repo")) == _short_repo(repo)]
    verdicts_all = [r for r in records if r.get("kind") == "verdict"]
    # Источник вердиктов (аудит П6): pr_merge — свёртка со слитым PR, review — маршрут ревью
    # (#663), manual — ручной score (поля source нет). status=ok сюда не входит: приёмка —
    # только вердикты. Перепись — по журналу как есть.
    sources = Counter(r.get("source") or "manual" for r in verdicts_all)
    # «оценено» для счётчика «без вердикта» — вердикт ревью или ручной score; факты о PR
    # (pr_merge, pr_sequence) задание не закрывают (круг 4)
    run_ids = {r.get("job_id") for r in records if r.get("kind") == "run" and isinstance(r.get("job_id"), str)}
    judged = {job_id for job_id in run_ids if effective_verdict(job_id, records)}
    groups: dict[tuple, list[dict]] = {}
    for record in records:
        # ответы участников совета (work_kind council, #672) метрики связок не искажают
        if record.get("kind") in ("run", "verdict") and record.get("work_kind") != "council":
            groups.setdefault(record_key(record), []).append(record)
    rows = []
    verdicts_chained = [r for r in records if r.get("kind") == "verdict" and r.get("source") != "pr_sequence"]
    iterations_by_key = chain_iterations(verdicts_chained)
    attempts_by_key, _ = attempts_per_accepted(records, scoring["half_life_days"],
                                               scoring["min_samples"], now)
    for key, items in sorted(groups.items(), key=lambda item: key_str(item[0])):
        score, n = key_score(items, scoring["half_life_days"], scoring["min_samples"], now)
        verdicts = _combo_quality_verdicts(items, records)
        runs = [r for r in items if r.get("kind") == "run"]
        # скорость сравнивается только внутри одного типа задачи (он в ключе); записи без
        # скоростных полей (старые) в метриках скорости пропускаются, в n и ПРИНЯТО участвуют
        speed_runs = [r for r in runs if "tokens_source" in r]
        elapsed = sorted(float(r["elapsed_s"]) for r in speed_runs if isinstance(r.get("elapsed_s"), (int, float)))
        tps = sorted(float(r["tokens_per_s"]) for r in speed_runs if isinstance(r.get("tokens_per_s"), (int, float)))
        low_data = len(elapsed) < scoring["speed_min_samples"]
        accepted = sum(1 for r in verdicts if r.get("verdict") == "accept")
        # задания связки без вердикта (#663): задания-правки окна, за которые вердикт ещё не
        # записан; у связки без заданий-правок столбца нет — None (режим из квитанции записи)
        fix_runs = [r for r in runs if _fix_run(r) and in_window(r)]
        no_verdict = sum(1 for r in fix_runs if r.get("job_id") not in judged) if fix_runs else None
        total_elapsed = sum(float(r["elapsed_s"]) for r in runs if isinstance(r.get("elapsed_s"), (int, float)))
        hours = total_elapsed / 3600
        per_hour = accepted / hours if hours > 0 else None
        iterations = iterations_by_key.get(key, [])
        rows.append({
            "key": key_str(key),
            "n": n,
            "score": None if score is None else round(score, 4),
            "low_data": low_data,
            "median_elapsed_s": None if low_data or not elapsed else round(median(elapsed), 2),
            "p90_elapsed_s": None if low_data or not elapsed else round(percentile_nearest_rank(elapsed, 0.9), 2),
            "median_tokens_per_s": None if len(tps) < scoring["speed_min_samples"] else round(median(tps), 2),
            "tokens_estimated": any(r.get("tokens_source") == "estimated" for r in speed_runs),
            "accept_share": None if not verdicts else round(accepted / len(verdicts), 4),
            "no_verdict": no_verdict,
            "accept_per_hour": None if low_data or per_hour is None else round(per_hour, 2),
            "mean_iterations": None if not iterations else round(sum(iterations) / len(iterations), 2),
            "attempts_per_accept": (None if (price := attempts_by_key.get(key)) is None
                                     else round(price, 2)),
        })
    runs = [r for r in records if r.get("kind") == "run"]
    # разрез запусков по виду работы (#662): старые записи без поля — группа unknown
    kind_counts = Counter(r.get("work_kind") or "unknown" for r in runs)
    kinds = [
        {"kind": name, "runs": count, "low_data": count < scoring["min_samples"]}
        for name, count in sorted(kind_counts.items(),
                                  key=lambda item: (-item[1], item[0] == "unknown", item[0]))
    ]
    # разрез по школам считает каждую запись run, включая отказ маршрута (status refused), —
    # как разрез по видам (ревью #665: одна запись — одна школа и один вид, итоги совпадают)
    school_counts = Counter(record_school(r) for r in runs)
    # сколько заданий-правок окна без вердикта (#663): приёмка — только вердикты, их нет —
    # качество связки по коду выхода не считается; ответы совета (#672) — не правки
    jobs_without_verdict = sum(1 for r in runs
                               if _fix_run(r) and in_window(r) and r.get("work_kind") != "council"
                               and r.get("job_id") not in judged)
    # разрез по комплектам (#666) — тот же принцип: каждая запись run, старые записи — «неизвестно»
    kit_counts = Counter(record_kit(r) for r in runs if r.get("work_kind") != "council")  # ответы совета — не запуски комплекта
    counts = Counter(r.get("model") for r in runs)
    total = sum(counts.values())
    targets = scoring["target_shares"]
    shares = [
        {"model": model, "actual": counts.get(model, 0) / total if total else None,
         "target": targets.get(model)}
        for model in sorted(targets, key=lambda m: -targets[m])
    ]
    shares += [
        {"model": model, "actual": count / total if total else None, "target": None}
        for model, count in sorted(counts.items(), key=lambda item: -item[1])
        if model not in targets and model is not None
    ]
    signal = None
    if targets and total:
        top = max(targets, key=lambda m: targets[m])  # самая дешёвая рабочая лошадка
        actual = counts.get(top, 0) / total
        if actual < targets[top]:
            signal = f"СИГНАЛ: доля {_visible(top)} {round(actual * 100)}% < цели {round(targets[top] * 100)}%"
    return {"keys": rows, "kinds": kinds, "shares": shares, "signal": signal,
            # запуски по школам: больше — выше, при равенстве — по имени; старые записи — «неизвестно»
            "schools": [{"school": school, "runs": count}
                        for school, count in sorted(school_counts.items(), key=lambda item: (-item[1], item[0]))],
            "jobs_without_verdict": jobs_without_verdict, "without_verdict_days": max(1, int(days)),
            # запуски по комплектам (#666): тот же порядок; старые записи — «неизвестно»
            "kits": [{"kit": kit, "runs": count}
                     for kit, count in sorted(kit_counts.items(), key=lambda item: (-item[1], item[0]))],
            "verdict_sources": dict(sorted(sources.items(), key=lambda item: (-item[1], item[0]))),
            "councils": _council_section(
                records, scoring.get("council_hold_days", DEFAULT_SCORING["council_hold_days"]),
                now, verdict_of or (lambda job_id: _round_verdict(job_id, records)))}


def _waits_epoch(row: dict) -> float | None:
    """Эпоха строки waits.jsonl; None — битое время: строка в окно не попадает."""
    value = row.get("ts")
    if not isinstance(value, str):
        return None
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except ValueError:
        return None


def compute_task_summary(records: list[dict], waits: list[dict], days: int = 30,
                         repo: str | None = None, now: float | None = None) -> dict:
    """Сводка по задачам и ожиданию слота за окно days (аудит П7). Только чтение журналов:
    задания — записи kind: run с job_id из scores.jsonl, ожидание — строки waits.jsonl
    (пишет hw_permit после выдачи слота и при отказе по таймауту). Число не выдумывается:
    нет записи в журнале — нет в сводке. Записи заданий с нечитаемым файлом решения (#754)
    отфильтрованы: их запуски ни в счётчики, ни в top_tasks не попадают."""
    records, _ = calc_records(records)  # (#754) единая точка фильтра нечитаемых
    now = time.time() if now is None else now
    cutoff = now - max(1, int(days)) * 86_400
    runs = [
        r for r in records
        if r.get("kind") == "run"
        and isinstance(r.get("ts"), (int, float)) and not isinstance(r.get("ts"), bool)
        and cutoff <= r["ts"] <= now
        and isinstance(r.get("job_id"), str)
        and (repo is None or _short_repo(r.get("repo")) == _short_repo(repo))
    ]

    def _task_key(record: dict) -> str | None:
        """Группа задачи: task_id, а без него — метка (возврат 1 Codex: метка — поле
        журнала, не задача, и группы по ней не мешают запуску)."""
        task = record.get("task_id")
        if isinstance(task, str) and task:
            return task
        label = record.get("label")
        return label if isinstance(label, str) and label else None

    with_task = [r for r in runs if isinstance(r.get("task_id"), str) and r.get("task_id")]
    counts = Counter(key for r in runs if (key := _task_key(r)) is not None)
    by_kind: dict[str, dict] = {}
    for row in waits:
        kind, waited = row.get("kind"), row.get("waited_s")
        if not isinstance(kind, str) or isinstance(waited, bool) or not isinstance(waited, (int, float)):
            continue
        epoch = _waits_epoch(row)
        if epoch is None or not cutoff <= epoch <= now:
            continue
        if repo is not None and _short_repo(row.get("repo")) != _short_repo(repo):
            continue
        bucket = by_kind.setdefault(kind, {"n": 0, "timeouts": 0, "values": []})
        bucket["n"] += 1
        bucket["timeouts"] += 0 if row.get("granted") is True else 1
        bucket["values"].append(waited)
    return {
        "days": max(1, int(days)),
        "jobs_with_task_id": len(with_task),
        "jobs_without_task_id": len(runs) - len(with_task),
        "top_tasks": [{"task_id": task, "jobs": count} for task, count in counts.most_common(5)],
        "waits": {
            kind: {
                "n": bucket["n"],
                "timeouts": bucket["timeouts"],
                "median_s": round(median(bucket["values"]), 1),
                "sum_s": round(sum(bucket["values"])),
            }
            for kind, bucket in sorted(by_kind.items())
        },
    }


def render_stats(data: dict) -> str:
    """Текстовая таблица: ключ, n, оценка, скорость (медиана/p90 с, ток/с, принят/ч),
    доля ПРИНЯТО, итерации до ПРИНЯТО, попытки на принятую (цена принятого результата;
    прочерк — неизвестно) и задания без вердикта. «Мало данных» — в скоростных ячейках при
    speed_min_samples без скоростных записей, в оценке — при min_samples без записей."""
    header = (f"{'ключ':<52} {'n':>4} {'оценка':>8} {'медиана с':>10} {'p90 с':>8} "
              f"{'ток/с':>7} {'принято':>8} {'прин/ч':>8} {'итер.':>6} {'поп./прин.':>10} {'без верд.':>9}")

    def cell(value, low: bool, fmt: str) -> str:
        if low:
            return "мало данных"
        return "-" if value is None else fmt.format(value)

    lines = [header]
    for row in data["keys"]:
        low = row.get("low_data", False)
        score = "мало данных" if row["score"] is None else f"{row['score']:.2f}"
        if low:
            tps = "мало данных"
        elif row["median_tokens_per_s"] is None:
            tps = "-"
        else:  # пометка ~: в выборке есть оценки токенов (tokens_source estimated)
            tps = ("~{:.0f}" if row.get("tokens_estimated") else "{:.0f}").format(row["median_tokens_per_s"])
        accept = "-" if row["accept_share"] is None else f"{round(row['accept_share'] * 100)}%"
        iterations = "-" if row["mean_iterations"] is None else f"{row['mean_iterations']:.1f}"
        per_accept = "-" if row.get("attempts_per_accept") is None else f"{row['attempts_per_accept']:.1f}"
        no_verdict = "-" if row.get("no_verdict") is None else str(row["no_verdict"])
        lines.append(
            f"{_visible(row['key']):<52} {row['n']:>4} {score:>8} "
            f"{cell(row['median_elapsed_s'], low, '{:.1f}'):>10} "
            f"{cell(row['p90_elapsed_s'], low, '{:.1f}'):>8} {tps:>7} {accept:>8} "
            f"{cell(row['accept_per_hour'], low, '{:.1f}'):>8} {iterations:>6} {per_accept:>10} {no_verdict:>9}"
        )
    if not data["keys"]:
        lines.append("оценок пока нет")
    sources = data.get("verdict_sources") or {}
    confirmed_sources = {name: count for name, count in sources.items() if name != "pr_sequence"}
    if confirmed_sources:
        lines.append("вердикты по источникам: "
                     + ", ".join(f"{_visible(name)} {count}" for name, count in confirmed_sources.items())
                     + " (приёмка — только вердикты; status=ok задания приёмкой не считается)")
    else:
        lines.append("подтверждённых вердиктов нет: «принято» пусто, status=ok задания приёмкой не считается")
    if sources.get("pr_sequence"):
        lines.append(f"pr_sequence {sources['pr_sequence']} (не сверены, в оценки не входят)")
    if (total := data.get("jobs_without_verdict")) is not None:
        window = data.get("without_verdict_days")
        lines.append(f"заданий без вердикта: {total}" + (f" за последние {window} дн." if window else "")
                     + " (приёмка — только вердикты)")
    lines.append("")
    lines.append("доля запусков по моделям (факт → цель):")
    for share in data["shares"]:
        actual = "-" if share["actual"] is None else f"{round(share['actual'] * 100)}%"
        target = "-" if share["target"] is None else f"{round(share['target'] * 100)}%"
        lines.append(f"  {_visible(share['model'])}: {actual} → {target}")
    if data["signal"]:
        lines.append(data["signal"])
    if data.get("schools"):
        lines.append("запусков по школам: " + ", ".join(
            f"{_school_label(item['school'])} {item['runs']}" for item in data["schools"]))
    if data.get("kits"):
        lines.append("запусков по комплектам: " + ", ".join(
            f"{_kit_label(item['kit'])} {item['runs']}" for item in data["kits"]))
    kinds = data.get("kinds") or []
    if kinds:
        lines.append("")
        lines.append("запуски по видам работы:")
        for item in kinds:
            name = "неизвестно" if item["kind"] == "unknown" else str(item["kind"])
            mark = " (мало данных)" if item.get("low_data") else ""
            lines.append(f"  {name}: {item['runs']}{mark}")
    councils = data.get("councils")
    if councils:
        def thousands(value) -> str:
            # целые без хвостового нуля, дробные как есть: 13 300 и 4 350.5
            return "-" if value is None else f"{value:,.10g}".replace(",", " ")

        def grade(value) -> str:
            return "-" if value is None else f"{value:.1f}"

        def seconds(value) -> str:
            return "-" if value is None else f"{value:.1f}"

        def state_word(item) -> str:
            if item["state"] == "early":
                left = math.ceil((float(item["ts"]) + councils["hold_days"] * 86_400 - time.time()) / 86_400)
                return f"рано (ещё {max(1, left)} дн.)"
            return COUNCIL_STATES[item["state"]]

        lines.append("")
        lines.append(f"советы (оценка через {councils['hold_days']} дн.): {councils['n']}")
        lines.append("  по составам:")
        for row in councils["by_composition"]:
            states = " · ".join(f"{COUNCIL_STATES[code]} {count}" for code, count in row["states"].items())
            tokens = (f"{thousands(row['sum_tokens'])}/{thousands(row['median_tokens'])}"
                      + ("~" if row["tokens_partial"] else ""))
            lines.append(f"    {_visible(row['composition'])}: советов {row['n']}, "
                         f"медиана {seconds(row['median_elapsed_s'])} с, токены {tokens}, "
                         f"слепая оценка {grade(row['mean_grade'])}, {states}")
        lines.append("  по участникам:")
        for row in councils["by_member"]:
            who = f"{row['agent']}/{row['model']}/{row['effort'] or '-'}"
            cost = "-" if row.get("cost") is None else str(row["cost"])
            lines.append(f"    {_visible(who)}: советов {row['n']}, медиана {seconds(row['median_elapsed_s'])} с, "
                         f"медиана токенов {thousands(row['median_tokens'])}, "
                         f"слепая оценка {grade(row['mean_grade'])}, стоимость {cost}")
        lines.append("  по советам:")
        lines.append("    (возраст по записи; работа: кругов / принято / возврат / ждут)")
        for item in councils["items"]:
            age = max(0, int((time.time() - float(item["ts"])) / 86_400))
            tasks = ", ".join(_visible(str(task)) for task in item["task_ids"] or [])
            if item["state"] in ("early", "revoked"):
                detail = "—"
            else:
                related = item["related"]
                detail = (f"работа: {related['jobs']} / {related['accepts']} / "
                          f"{related['returns']} / {related['waiting']}")
            lines.append(f"    {_visible(str(item['council_id']))}  задачи {tasks or '-'}  "
                         f"{age} дн.  {state_word(item)}  {detail}")
    tasks = data.get("tasks")
    if tasks:
        lines.append("")
        lines.append(f"задачи и ожидание слота (последние {tasks['days']} дн.):")
        lines.append(f"  заданий с task_id: {tasks['jobs_with_task_id']}, "
                     f"без task_id: {tasks['jobs_without_task_id']}")
        if tasks.get("waits_unavailable"):
            lines.append("  ожидание слота: журнал недоступен (путь permit не определился)")
        for kind, row in tasks["waits"].items():
            timeouts = f", отказов {row['timeouts']}" if row["timeouts"] else ""
            lines.append(f"  ожидание слота {kind}: медиана {row['median_s']} с, "
                         f"сумма {row['sum_s']} с, строк {row['n']}{timeouts}")
        if tasks["top_tasks"]:
            lines.append("  топ задач: " + ", ".join(
                f"{item['task_id']} ×{item['jobs']}" for item in tasks["top_tasks"]))
    return "\n".join(lines)


def cmd_stats(repo: str | None = None, as_json: bool = False, days: int = 30) -> dict | None:
    """hw-run stats [--repo R] [--days N] [--json]. Текст — таблица в stdout; --json — словарь наверх.
    Блок tasks — сводка по задачам и ожиданию слота за окно (аудит П7), только чтение журналов;
    счётчик «заданий без вердикта» — за то же окно."""
    scoring = load_scoring(warn=_warn)
    records = _with_receipt_modes(read_records())  # режим старых записей — из request.json задания
    days = 30 if days is None else days
    data = compute_stats(records, scoring, repo=repo, days=days)
    data["tasks"] = compute_task_summary(records, read_waits(), days=days, repo=repo)
    if waits_path() is None:  # путь журнала не определился: сводка пустая, в тексте пометка (возврат 2)
        data["tasks"]["waits_unavailable"] = True
    if as_json:
        return data
    print(render_stats(data))
    return None


# --- отчёт «кто что делает и насколько хорошо» (решение владельца 23.11.2026) ---------------------

REPORT_DEFAULT_DAYS = 14   # окно отчёта без --days (обычный stats держит 30)
REPORT_RESULT_LIMIT = 2 * 1024 * 1024  # result.json больше не читается: там лежит ответ агента
GH_TIMEOUT_S = 60          # один вызов gh pr list на репозиторий
PR_LIMIT = 300
PROPOSE_MIN_DIFF_PTS = 10  # смена ступени/уровня предлагается при разнице доли ≥ 10 п.п.
CHEAP_COSTS = ("free", "cheap")        # «бесплатная/дешёвая» связка для предложения
JOB_NAME_RE = re.compile(r"^job-(\d{8}T\d{6})-[0-9a-f]{6,}$")
ACCEPTANCE_FILES = ("acceptance.json", "accepted.json")  # квитанции hw_accept


def _job_epoch(job_id: str) -> float | None:
    """Время старта из имени папки job-YYYYMMDDTHHMMSS-xxxxxx (местное время стартера:
    mergedAt из gh приходит в UTC, сравнение всё равно epoch-к-epoch)."""
    match = JOB_NAME_RE.fullmatch(job_id or "")
    if match is None:
        return None
    try:
        return datetime.datetime.strptime(match.group(1), "%Y%m%dT%H%M%S").timestamp()
    except ValueError:
        return None


def _report_str(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _report_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        converted = float(value)
    except OverflowError:
        return None
    return converted if math.isfinite(converted) else None


def collect_job_results(root: Path | None = None, days: int = REPORT_DEFAULT_DAYS,
                        now: float | None = None) -> list[dict]:
    """result.json завершённых заданий окна days. Читаются только поля отчёта; папка без
    результата, чужая или битая пропускается — отчёт по тому, что реально есть."""
    now = time.time() if now is None else now
    if root is None:
        import hw_run
        root = hw_run.jobs_root()
    cutoff = now - max(1, int(days)) * 86_400
    jobs = []
    if not Path(root).is_dir():
        return jobs
    for folder in sorted(Path(root).glob("job-*")):
        epoch = _job_epoch(folder.name)
        if epoch is None or not cutoff <= epoch <= now + 3600:  # небольшой перекос часов вперёд терпим
            continue
        try:
            handle, size = _read_small(folder / "result.json", REPORT_RESULT_LIMIT)
            with handle:
                raw = handle.read(size)
            data = json.loads(raw.decode("utf-8", "replace"))
        except (OSError, ValueError, RecursionError):
            continue  # нет результата, симлинк, слишком большой или битый — задания в отчёте нет
        if not isinstance(data, dict):
            continue
        if data.get("work_kind") == "council":
            continue  # ответ участника совета (#672): в отчёт и свёртку не попадает
        status = _report_str(data.get("status"))
        mode = _report_str(data.get("mode"))
        jobs.append({
            "job_id": folder.name,
            "ts": epoch,
            "agent": _report_str(data.get("agent")) or "-",
            "model": _report_str(data.get("model_key") or data.get("requested_model")) or "-",
            "effort": _report_str(data.get("effort")) or "-",
            "task_type": normalize_task_type(_report_str(data.get("task_type")), mode),
            "mode": mode or "-",
            "status": status,
            "ok": status == "ok" and data.get("effort_match") is not False,
            "elapsed_s": _report_number(data.get("elapsed_s")),
            "workdir": _report_str(data.get("workdir")),
            "branch": _report_str(data.get("branch")),
            "head_start": _report_str(data.get("head_start")),  # аудит П7: HEAD до задания
            "head_end": _report_str(data.get("head_end")),  # и после: видно, коммитил ли агент
            "task_id": _report_str(data.get("task_id")),
            "label": _report_str(data.get("label")),
        })
    return jobs


def combo_of(job: dict) -> tuple:
    return tuple(job[field] for field in ("agent", "model", "effort", "task_type"))


class Excluded(int):
    """Исключённое из «с первого раза»: int — число копий (прежний смысл второго
    значения task_rounds), поле jobs — число запусков; оба счётчика идут в шапку
    отчёта (по заданиям и по копиям)."""

    jobs: int

    def __new__(cls, jobs: int, copies: int) -> Excluded:
        excluded = super().__new__(cls, copies)
        excluded.jobs = jobs
        excluded.copies = copies
        return excluded


def task_key(job: dict) -> tuple | None:
    """Ключ задачи запуска: task_id (он глобален), иначе (рабочая копия, метка label),
    иначе (рабочая копия, ветка branch), иначе None — вакансия под «вся копия».
    Сорт в кортеже не даёт (копия, метка 'x') склеиться с (копия, ветка 'x')."""
    if job["task_id"]:
        return ("id", job["task_id"])
    if job["label"]:
        return ("label", job["workdir"], job["label"])
    if job["branch"]:
        return ("branch", job["workdir"], job["branch"])
    return None


def _make_task(key: tuple, items: list[dict]) -> dict:
    """Задача: круги (implementation-запуски по времени), каждый приписан связке, которая
    его делала; «с первого раза» — круг всего один и он ok."""
    items = sorted(items, key=lambda job: job["ts"])
    return {
        "key": key,
        "workdir": items[0]["workdir"],
        "rounds": [{"combo": combo_of(job), "ok": job["ok"]} for job in items],
        "first_time": len(items) == 1 and items[0]["ok"],
    }


def task_rounds(jobs: list[dict]) -> tuple[list[dict], Excluded]:
    """«Сколько кругов до готового». Задача = task_id запуска (глобален); без него —
    (рабочая копия, label), затем (рабочая копия, branch); без всех ключей — вся копия,
    но только если в ней нет следов нескольких задач. Следы: в копии есть запуски с
    task_id/label/branch И запуски без них — «неизвестная ветка» не приписывается
    ни одной задаче, а исключается из «с первого раза» и попадает в счётчики
    (Excluded: по запускам и по копиям, оба — в шапке отчёта)."""
    by_dir: dict[str, list[dict]] = {}
    for job in jobs:
        if job["mode"] == "implementation" and job["workdir"]:
            by_dir.setdefault(job["workdir"], []).append(job)
    keyed: dict[tuple, list[dict]] = {}
    tasks: list[dict] = []
    excluded_jobs = 0
    excluded_copies = 0
    for workdir, items in by_dir.items():
        plain = [job for job in items if task_key(job) is None]
        with_keys = [job for job in items if task_key(job) is not None]
        for job in with_keys:
            keyed.setdefault(task_key(job), []).append(job)
        if with_keys and plain:
            excluded_jobs += len(plain)  # копия со следами нескольких задач: некуда отнести
            excluded_copies += 1
        elif not with_keys:
            tasks.append(_make_task(("dir", workdir), plain))  # старая копия без ключей
    tasks.extend(_make_task(key, items) for key, items in keyed.items())
    return tasks, Excluded(excluded_jobs, excluded_copies)


def _row_sort_key(row: dict) -> tuple:
    """Честный порядок таблицы: доля «с первого раза» (у связок без этих данных — ниже
    всех с данными), затем «без сбоя», затем медиана минут. Один источник для таблицы
    и выбора «лучшей» связки в предложении."""
    return (
        row["first_time_share"] is None,
        -(row["first_time_share"] or 0),
        -row["ok_share"],
        row["median_min"] if row["median_min"] is not None else float("inf"),
    )


def combo_rows(jobs: list[dict], tasks: list[dict], min_samples: int,
               marks: dict[str, str] | None = None) -> list[dict]:
    """Строка на связку agent/model/effort/task_type: запусков, доля без сбоя, медиана
    минут, задачи с участием связки («с первого раза», круги этой связки) и «влито»,
    если данные принятия есть. Сортировка — _row_sort_key."""
    grouped: dict[tuple, list[dict]] = {}
    for job in jobs:
        grouped.setdefault(combo_of(job), []).append(job)
    rows = []
    for combo, items in grouped.items():
        my_tasks = [t for t in tasks if any(r["combo"] == combo for r in t["rounds"])]
        elapsed = sorted(v for j in items if (v := j["elapsed_s"]) is not None)
        median_min = round(median(elapsed) / 60, 1) if elapsed else None
        ok_ok = sum(1 for j in items if j["ok"])
        first_ok = sum(1 for t in my_tasks if t["first_time"])
        first_total = len(my_tasks)
        own_rounds = sum(1 for t in my_tasks for r in t["rounds"] if r["combo"] == combo)
        merged_share = None
        evaluable = 0
        if marks is not None:
            evaluable = sum(1 for j in items if j["mode"] == "implementation"
                            and (j["branch"] or marks.get(j["job_id"])))
            if evaluable:
                merged_share = (sum(1 for j in items if j["mode"] == "implementation"
                                    and marks.get(j["job_id"])) / evaluable)
        rows.append({
            "combo": key_str(combo),
            "agent": combo[0], "model": combo[1], "effort": combo[2], "task_type": combo[3],
            "jobs": len(items),
            "tasks": first_total,
            "ok_share": round(ok_ok / len(items), 4),
            "ok_counts": [ok_ok, len(items)],
            "first_time_share": None if not first_total else round(first_ok / first_total, 4),
            "first_time_counts": None if not first_total else [first_ok, first_total],
            "avg_rounds": None if not first_total else round(own_rounds / first_total, 2),
            "median_min": median_min,
            "evaluable": None if marks is None else evaluable,
            "merged_share": None if merged_share is None else round(merged_share, 4),
            "low_data": len(items) < min_samples,
        })
    rows.sort(key=_row_sort_key)
    return rows


def _workdir_origin(workdir: str) -> str | None:
    """URL remote origin рабочей копии (git запускается с чтением, только здесь); нет — None."""
    try:
        proc = subprocess.run(["git", "-C", workdir, "remote", "get-url", "origin"],
                              capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    url = (proc.stdout or "").strip()
    return url if proc.returncode == 0 and url else None


def default_gh_runner(url: str, *, exact: bool = False) -> list:
    """ОДИН вызов gh pr list на репозиторий, без перебора страниц."""
    fields = "headRefName,mergedAt,number"
    if exact:
        fields += ",state,baseRefName,headRefOid"
    proc = subprocess.run(
        ["gh", "pr", "list", "-R", url, "--state", "merged", "--limit", str(PR_LIMIT),
         "--json", fields],
        capture_output=True, text=True, timeout=GH_TIMEOUT_S, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"gh exit {proc.returncode}")
    data = json.loads(proc.stdout)
    if not isinstance(data, list):
        raise ValueError("gh вернул не список")
    return data


def _pr_epoch(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.timestamp()


def acceptance_marks(jobs: list[dict], root: Path | None = None, git_remote=None,
                     gh_runner=None, *, pr_observations: dict | None = None) -> tuple[dict[str, str], str]:
    """Принятие заданий: job_id → 'receipt' (квитанция hw_accept) или 'pr' (ветка влита).
    Второе — режим: ok (есть данные для столбца), receipts (только квитанции), off (считать
    нечего), failed (gh не удался — отчёт без столбца «влито», не падает). Влито = ветка
    задания в merged PR и это последнее implementation-задание ветки до mergedAt."""
    if root is None:
        import hw_run
        root = hw_run.jobs_root()
    if git_remote is None:
        git_remote = _workdir_origin
    root = Path(root)
    marks: dict[str, str] = {}
    impl = [j for j in jobs if j["mode"] == "implementation"]
    for job in impl:
        for name in ACCEPTANCE_FILES:
            try:
                if (root / job["job_id"] / name).is_file():
                    marks[job["job_id"]] = "receipt"
                    break
            except OSError:
                continue
    if gh_runner is None:
        return marks, ("receipts" if marks else "off")
    # уникальные репозитории по URL origin; рабочая копия исчезла — задания без URL в PR не попадают
    origins: dict[str, str | None] = {}
    for job in impl:
        if job["branch"] and job["workdir"] and job["workdir"] not in origins \
                and os.path.isdir(job["workdir"]):
            origins[job["workdir"]] = git_remote(job["workdir"])
    by_url: dict[str, list[dict]] = {}
    for workdir, url in origins.items():
        if url:
            by_url.setdefault(url, []).extend(
                j for j in impl if j["workdir"] == workdir and j["branch"])
    if not by_url:
        return marks, ("receipts" if marks else "off")
    merged: dict[tuple[str, str], list[float]] = {}
    try:
        for url in by_url:
            prs = gh_runner(url)
            if pr_observations is not None:
                for workdir in {j["workdir"] for j in by_url[url]}:
                    pr_observations[workdir] = (url, prs)
            for pr in prs:
                if not isinstance(pr, dict):
                    continue
                branch, epoch = pr.get("headRefName"), _pr_epoch(pr.get("mergedAt"))
                if isinstance(branch, str) and branch and epoch is not None:
                    merged.setdefault((url, branch), []).append(epoch)
    except Exception:
        return marks, "failed"  # нет сети или gh не авторизован: отчёт без столбца, не падение
    for (url, branch), merge_times in merged.items():
        branch_jobs = sorted((j for j in by_url[url] if j["branch"] == branch), key=lambda j: j["ts"])
        for merge in merge_times:
            before = [j for j in branch_jobs if j["ts"] <= merge]
            if before:  # последнее задание ветки до merge — то, чья работа попала в PR
                marks.setdefault(before[-1]["job_id"], "pr")
    return marks, "ok"


def _money_map() -> dict[str, dict]:
    """агент → {'cost': cost из roster, 'models': {ключ: 'paid' для платных}}. Источники
    платности: cost: paid у агента в roster и paid_runtimes реестра — проверяются по cli
    агента (hw_run.cli), как при реальном запуске, а не по provider. Реестр не читается —
    платность решает roster, предложение не падает."""
    import hw_run
    try:
        data = _expand_roster(yaml.safe_load(roster_path().read_text(encoding="utf-8")) or {})
    except (OSError, yaml.YAMLError):
        return {}
    try:
        registry = hw_run.model_registry()
    except Exception:
        registry = None
    result = {}
    for entry in data.get("models") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        recipe = entry.get("hw_run") or {}
        runtime = recipe.get("cli") if isinstance(recipe.get("cli"), str) else None
        cost = entry.get("cost") if isinstance(entry.get("cost"), str) else None
        models = {}
        for key in (recipe.get("models") or {}):
            if not isinstance(key, str):
                continue
            paid = cost == "paid"
            if not paid and registry is not None:
                try:
                    found = registry.find(key)
                    paid = found is not None and registry.money_refusal(key, found, runtime=runtime) is not None
                except Exception:
                    paid = False
            models[key] = "paid" if paid else "ok"
        result[entry["id"]] = {"cost": cost, "models": models}
    return result


def _pair_metric(best: dict, current: dict, min_samples: int) -> tuple:
    """Сравнение двух строк по одной метрике: «с первого раза» — только если она есть у
    обеих по ≥ min_samples задачам (иначе «без сбоя» по запускам). Доли — точные дроби
    целых счётчиков: порог в п.п. сравнивается без float-погрешности (7/10 против 6/10 —
    предлагается). Последний элемент — подпись n: «задач» или «запусков»."""
    if (best["first_time_counts"] is not None and current["first_time_counts"] is not None
            and best["first_time_counts"][1] >= min_samples
            and current["first_time_counts"][1] >= min_samples):
        return ("с первого раза",
                Fraction(*best["first_time_counts"]), Fraction(*current["first_time_counts"]),
                best["first_time_counts"][1], current["first_time_counts"][1], "задач")
    return ("без сбоя",
            Fraction(*best["ok_counts"]), Fraction(*current["ok_counts"]),
            best["ok_counts"][1], current["ok_counts"][1], "запусков")


def _significant_lift(best_v: Fraction, current_v: Fraction) -> bool:
    """Разница долей ≥ PROPOSE_MIN_DIFF_PTS п.п., точно на дробях целых счётчиков."""
    return (best_v - current_v) * 100 >= PROPOSE_MIN_DIFF_PTS


def _proposable(row: dict, money: dict) -> bool:
    """Кандидат предложения: известные агент и модель (не «-»), не платная."""
    entry = money.get(row["agent"]) or {}
    if row["model"] == "-" or row["agent"] == "-":
        return False
    return not (entry.get("cost") == "paid" or (entry.get("models") or {}).get(row["model"]) == "paid")


def stack_proposal(rows: list[dict], current_pick: tuple | None,
                   money: dict, min_samples: int, current_why: str | None = None) -> dict:
    """Предложение стека одного вида работы: лучшая неплатная связка с известным уровнем
    и n ≥ min_samples ЗАДАЧ (не запусков) против первой ступени в том виде, в каком её
    реально выбирает suggest сейчас (current_pick = выбор suggest_choice; отказ —
    current_why для строки «suggest не выбрал (почему)»). Все поля «текущий выбор»
    (current_model, current_agent, current_effort) — из этого же выбора suggest, без
    подмешивания первой ступени лестницы. Смена предлагается, когда связки разные и
    выигрыш ≥ 10 п.п. по точным дробям. Платные не предлагаются никогда. best None —
    строки report объясняет почему (why)."""
    enough = [r for r in rows
              if r["effort"] != "-" and r["tasks"] >= min_samples and _proposable(r, money)]
    cheap_pool = [r for r in enough
                  if (money.get(r["agent"]) or {}).get("cost") in CHEAP_COSTS]
    pool = sorted(cheap_pool or enough, key=_row_sort_key)
    best = pool[0] if pool else None
    current = None
    if current_pick is not None:
        wanted = (current_pick[0], current_pick[1], current_pick[2] or "-")
        current = next((r for r in rows if (r["agent"], r["model"], r["effort"]) == wanted), None)
    suggest, reason = False, ""
    if best is not None and current is not None and best["combo"] != current["combo"]:
        metric, best_v, cur_v, best_n, cur_n, unit = _pair_metric(best, current, min_samples)
        if _significant_lift(best_v, cur_v):
            suggest = True
            reason = (f"{metric} {_pct(float(best_v))} против {_pct(float(cur_v))} "
                      f"(n {best_n} {unit} против {cur_n} {unit}), "
                      f"медиана {best['median_min']} против {current['median_min']} мин")
    why = None
    if best is None:
        why = (f"среди неплатных связок нет такой, где известен уровень и задач хотя бы "
               f"{min_samples}" + ("" if cheap_pool else "; дешёвых с данными тоже нет"))
    return {
        "best": best["combo"] if best is not None else None,
        "best_model": best["model"] if best is not None else None,
        "current": current["combo"] if current is not None else None,
        "current_model": None if current_pick is None else current_pick[1],
        "current_agent": None if current_pick is None else current_pick[0],
        "current_effort": None if current_pick is None else current_pick[2],
        "current_pick": None if current_pick is None else [current_pick[0], current_pick[1], current_pick[2] or "-"],
        "current_why": current_why,
        "cheap_pool": bool(cheap_pool),
        "suggest": suggest,
        "reason": reason,
        "why": why,
    }


def level_proposals(rows: list[dict], money: dict, min_samples: int) -> list[dict]:
    """Уровни одной модели расходятся ≥ 10 п.п. (точные дроби) по основной доле —
    предлагается уровень, где доля выше; платные связки и модели без уровней («-»)
    в сравнении не участвуют. Подпись n — «задач» или «запусков» по метрике."""
    by_model: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        if not row["low_data"] and _proposable(row, money) and row["effort"] != "-":
            by_model.setdefault((row["agent"], row["model"]), []).append(row)
    out = []
    for (agent, model), items in sorted(by_model.items()):
        if len(items) < 2:
            continue
        graded = sorted(items, key=_row_sort_key)
        top, bottom = graded[0], graded[-1]
        metric, top_v, bottom_v, top_n, bottom_n, unit = _pair_metric(top, bottom, min_samples)
        if not _significant_lift(top_v, bottom_v):
            continue
        out.append({
            "agent": agent,
            "model": model,
            "prefer": top["effort"],
            "avoid": bottom["effort"],
            "metric": metric,
            "prefer_share": float(top_v),
            "avoid_share": float(bottom_v),
            "prefer_n": top_n,
            "avoid_n": bottom_n,
            "unit": unit,
        })
    return out


def _type_aggregate(jobs: list[dict], task_type: str) -> dict:
    """Сводка одного вида работы за окно: задания, доля без сбоя, медиана минут."""
    items = [j for j in jobs if j["task_type"] == task_type]
    elapsed = sorted(v for j in items if (v := j["elapsed_s"]) is not None)
    return {
        "jobs": len(items),
        "ok_share": round(sum(1 for j in items if j["ok"]) / len(items), 4) if items else None,
        "median_min": round(median(elapsed) / 60, 1) if elapsed else None,
    }


def build_report_data(jobs: list[dict], prev_jobs: list[dict], scoring: dict,
                      marks: dict[str, str] | None = None, pr_mode: str = "off",
                      days: int = REPORT_DEFAULT_DAYS, now: float | None = None,
                      money: dict | None = None,
                      current_picks: dict | None = None) -> dict:
    """Данные отчёта: итоги окна, по видам работы таблицы связок, сравнение с прошлым
    периодом, предложение стека и уровней (code/large — ревьюер смен не касается);
    check/review — без предложения стека, но со строкой текущей ступени suggest.
    current_picks — первые ступени в том виде, в каком их выбирает suggest, в форме
    {вид: {"pick": (агент, модель, уровень) | None, "why": str | None}} (см.
    _current_first_steps); без них текущая ступень показывается без сопоставления."""
    now = time.time() if now is None else now
    money = _money_map() if money is None else money
    tasks, excluded = task_rounds(jobs)
    min_samples = scoring["min_samples"]
    cutoff = now - max(1, int(days)) * 86_400
    status_known = [j for j in jobs if j["status"]]
    data = {
        "days": max(1, int(days)),
        "period": {
            "from": datetime.datetime.fromtimestamp(cutoff).strftime("%d.%m.%Y %H:%M"),
            "to": datetime.datetime.fromtimestamp(now).strftime("%d.%m.%Y %H:%M"),
        },
        "totals": {
            "jobs": len(jobs),
            "hours": round(sum(v for j in jobs if (v := j["elapsed_s"]) is not None) / 3600, 1),
            "failure_share": (round(sum(1 for j in status_known if not j["ok"]) / len(status_known), 4)
                              if status_known else None),
        },
        "pr_mode": pr_mode,
        "excluded_copies": excluded.copies,
        "excluded_jobs": excluded.jobs,
        "types": {},
    }
    for task_type in TASK_TYPES:
        type_jobs = [j for j in jobs if j["task_type"] == task_type]
        if not type_jobs:
            continue
        rows = combo_rows(type_jobs, tasks, min_samples, marks)
        block = {"rows": rows, "min_samples": min_samples}
        prev_agg, cur_agg = _type_aggregate(prev_jobs, task_type), _type_aggregate(type_jobs, task_type)
        block["comparison"] = {"previous": prev_agg, "current": cur_agg}
        step = (current_picks or {}).get(task_type) or {}
        block["current_step"] = {"pick": None if step.get("pick") is None else list(step["pick"]),
                                 "why": step.get("why")}
        if task_type in ("code", "large"):  # ревьюер Codex сменами стека не трогается
            block["proposal"] = stack_proposal(rows, step.get("pick"), money, min_samples,
                                               current_why=step.get("why"))
            block["levels"] = level_proposals(rows, money, min_samples)
        # столбец «влито» только когда принятие реально проверялось: merged PR (ok) или
        # квитанции приёмки; при «off» и «failed» «0%» без проверки было бы ложью
        if pr_mode not in ("ok", "receipts"):
            for row in block["rows"]:
                row["merged_share"], row["evaluable"] = None, None
        data["types"][task_type] = block
    return data


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{round(value * 100)}%"


def _step_line(block: dict) -> str | None:
    """Строка текущей ступени: то, что сейчас выбирает hw-run suggest (suggest_choice);
    ничего не выбрал — причина. Нет данных о ступени — строки нет."""
    step = block.get("current_step") or {}
    if step.get("pick"):
        return (f"Первая ступень сейчас (выбор suggest) — "
                f"{'/'.join(part or '-' for part in step['pick'])}.")
    if step.get("why"):
        return f"Первая ступень сейчас: suggest не выбрал ({step['why']})."
    return None


def render_report(data: dict) -> str:
    """Markdown, понятный не-программисту: сначала итоги периода, потом по видам работы
    таблицы связок (сортировка: с первого раза → без сбоя → медиана), сравнение с прошлым
    периодом и предложения. «Мало данных» — отдельной строкой, не в таблице."""
    totals, lines = data["totals"], []
    lines.append(f"# hw-run: отчёт за {data['days']} дн.")
    lines.append("")
    lines.append(f"Период: {data['period']['from']} — {data['period']['to']} (местное время). "
                 f"Запусков: {totals['jobs']}; время исполнителей: {totals['hours']} ч; "
                 f"сбоев: {_pct(totals['failure_share'])}.")
    lines.append("")
    lines.append(f"Исключено из «с первого раза»: запусков без task_id/label/ветки в копиях "
                 f"с несколькими задачами — {data['excluded_jobs']}; таких копий — "
                 f"{data['excluded_copies']}.")
    lines.append("")
    for task_type, block in data["types"].items():
        min_n = block.get("min_samples")
        good = [r for r in block["rows"] if not r["low_data"]]
        low = [r for r in block["rows"] if r["low_data"]]
        lines.append(f"## {task_type}")
        lines.append("")
        if good:
            with_pr = any(r["merged_share"] is not None for r in good)
            head = ("| связка | запусков | без сбоя | с первого раза | кругов | медиана, мин | "
                    + ("влито | " if with_pr else ""))
            lines.append(head)
            lines.append("|---|---:|---:|---:|---:|---:|" + ("---:|" if with_pr else ""))
            for r in good:
                cells = [
                    _visible(r["combo"]), str(r["jobs"]), _pct(r["ok_share"]),
                    _pct(r["first_time_share"]),
                    "-" if r["avg_rounds"] is None else f"{r['avg_rounds']:.1f}",
                    "-" if r["median_min"] is None else f"{r['median_min']:.1f}",
                ]
                if with_pr:
                    cells.append(_pct(r["merged_share"]))
                lines.append("| " + " | ".join(cells) + " |")
        else:
            lines.append("Данных за период мало.")
        if low:
            detail = ", ".join(f"{_visible(r['combo'])} (запусков: {r['jobs']})" for r in low)
            lines.append("")
            lines.append(f"Мало данных (меньше {min_n} запусков): {detail}.")
        prev, cur = block["comparison"]["previous"], block["comparison"]["current"]
        if prev["jobs"] and cur["jobs"]:
            share_word = ("выше" if cur["ok_share"] > prev["ok_share"]
                          else "ниже" if cur["ok_share"] < prev["ok_share"] else "без изменений")
            time_word = ("ниже" if cur["median_min"] < prev["median_min"]
                         else "выше" if cur["median_min"] > prev["median_min"] else "без изменений")
            lines.append("")
            lines.append(f"Сравнение с прошлым периодом: без сбоя {_pct(prev['ok_share'])} → "
                         f"{_pct(cur['ok_share'])} ({share_word}), медиана "
                         f"{prev['median_min']:.1f} → {cur['median_min']:.1f} мин ({time_word}).")
        if "proposal" not in block:  # check/review: без «Стека», но с текущей ступенью suggest
            if step := _step_line(block):
                lines.append("")
                lines.append(step)
        proposal = block.get("proposal")
        if proposal:
            lines.append("")
            if proposal["best"] is None:
                lines.append(f"Стек: предложения нет — {proposal['why']}.")
                if step := _step_line(block):  # без лучшей связки ступень всё равно названа
                    lines.append(step)
            else:
                if proposal["current"]:
                    current = proposal["current"]
                elif proposal["current_pick"]:
                    current = "/".join(proposal["current_pick"]) + " — данных нет"
                elif proposal["current_why"]:
                    current = f"suggest не выбрал ({proposal['current_why']})"
                else:
                    current = "не задана"
                lines.append(f"Стек: лучшая по данным — {proposal['best']}; "
                             f"первая ступень сейчас (выбор suggest) — {current}.")
                if proposal["suggest"]:
                    lines.append(f"**Предлагается поменять: {proposal['current']} → {proposal['best']}. "
                                 f"Почему: {proposal['reason']}.**")
                if not proposal["cheap_pool"] and proposal["best"]:
                    lines.append("(Бесплатных/дешёвых связок с достаточными данными нет — «лучшая» среди остальных неплатных.)")
        for level in block.get("levels") or []:
            lines.append("")
            lines.append(f"Уровень: у {level['agent']}/{level['model']} на {task_type} лучше "
                         f"{level['prefer']} — "
                         f"{level['metric']} {_pct(level['prefer_share'])} против {_pct(level['avoid_share'])} "
                         f"(n {level['prefer_n']} {level['unit']} против {level['avoid_n']} {level['unit']}); "
                         f"{level['avoid']} не нужен.")
        lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("Как читать: «с первого раза» — доля задач связки, закрытых одним")
    lines.append("implementation-запуском со статусом ok; «кругов» — среднее число запусков")
    lines.append("связки на задачу, где она участвовала. Задача = task_id запуска; без него —")
    lines.append("метка label или ветка branch вместе с рабочей копией; запуски без всех")
    lines.append("трёх — задача по рабочей копии, но только если в копии нет следов")
    lines.append("нескольких задач (см. шапку). Приближение: смешанную копию нельзя")
    lines.append("разложить точно. Порядок таблицы: доля «с первого раза» (у связок")
    lines.append("без этих данных — ниже всех), затем «без сбоя», затем медиана минут. Связки с")
    lines.append("малым числом запусков — в «мало данных».")
    if data["pr_mode"] == "failed":
        lines.append("«влито» в этот раз не посчитано: gh не отработал (сеть или авторизация).")
    elif data["pr_mode"] == "receipts":
        lines.append("«влито» посчитано только по квитанциям приёмки; merged PR не запрашивались (без --with-prs).")
    return "\n".join(lines)


def _current_first_steps(scoring: dict, task_types: tuple, records: list[dict] | None = None,
                         now: float | None = None, error: Exception | None = None) -> dict:
    """Первые ступени в том виде, в каком их выбирает hw-run suggest сейчас (возврат
    Codex, круги 2–3): suggest_choice — та же функция, что у CLI suggest, с теми же
    записями оценок и порогом; первая ступень лестницы сюда больше не замешивается.
    Отказ (нет ступени/агента, roster не читается) — pick None и причина why для
    строки «suggest не выбрал (почему)»; отчёт не падает и предложения из истории
    не рисует."""
    picks: dict[str, dict] = {}
    if records is None and error is None:
        try:
            records = read_records()
        except (OSError, ScoresError) as exc:
            error = exc
    for task_type in task_types:
        try:
            if error is not None:
                raise error
            chosen, _reason = suggest_choice(task_type, scoring=scoring, records=records, now=now)
        except (OSError, yaml.YAMLError, ScoresError) as exc:
            picks[task_type] = {"pick": None, "why": str(exc)}
            continue
        picks[task_type] = {"pick": chosen, "why": None}
    return picks


def cmd_report(days: int = REPORT_DEFAULT_DAYS, out: str | None = None, as_json: bool = False,
               with_prs: bool = False, repo: str | None = None, now: float | None = None,
               accepted_work: bool = False, until: str | None = None, follow_up_until: str | None = None) -> None:
    """hw-run stats --report [--days N] [--with-prs] [--out F] [--json]: понятная картина
    «кто что делает и насколько хорошо». Живые журналы читаются, ничего в них не пишется."""
    scoring = load_scoring(warn=_warn)
    now = time.time() if now is None else now
    pr_observations = lookup_prs = None
    gh = default_gh_runner if with_prs else None
    if accepted_work:
        import hw_run
        import hw_work_stats

        observed_at = now
        now = hw_work_stats.parse_cutoff(until) if until is not None else observed_at
        follow_up = hw_work_stats.parse_cutoff(follow_up_until) if follow_up_until is not None else now
        if not now <= follow_up <= observed_at:
            raise ScoresError("границы отчёта: --until ≤ --follow-up-until ≤ текущее время")
        if not 1 <= days <= 3650 or now - days * 86_400 <= 0:
            raise ScoresError("окно принятой работы: --days от 1 до 3650, начало после 1970 года")
        if with_prs:
            pr_observations = {}
            inventories = {}

            def gh(url):
                if url not in inventories:
                    try:
                        inventories[url] = default_gh_runner(url, exact=True)
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, RecursionError):
                        inventories[url] = None
                if inventories[url] is None:
                    raise RuntimeError("PR inventory unavailable")
                return inventories[url]

            def lookup_prs(workdir):
                if os.path.isdir(workdir) and (url := _workdir_origin(workdir)):
                    try:
                        return url, gh(url)
                    except RuntimeError:
                        pass
                return None

    def _filter(records: list[dict]) -> list[dict]:
        if not repo:
            return records
        wanted = _short_repo(repo)
        return [j for j in records
                if j["workdir"] and _short_repo(repo_name(j["workdir"])) == wanted]

    jobs = _filter(collect_job_results(days=days, now=now))
    cutoff = now - max(1, int(days)) * 86_400
    prev_jobs = [j for j in collect_job_results(days=max(1, int(days)) * 2, now=now)
                 if j["ts"] < cutoff]
    prev_jobs = _filter(prev_jobs)
    marks, pr_mode = acceptance_marks(jobs, gh_runner=gh, pr_observations=pr_observations)
    try:
        raw_records, journal_error = read_records(), None
    except (ScoresError, OSError) as exc:
        raw_records, journal_error = None, exc
    data = build_report_data(jobs, prev_jobs, scoring, marks=marks, pr_mode=pr_mode,
                             days=days, now=now,
                             current_picks=_current_first_steps(scoring, TASK_TYPES, raw_records, now, journal_error))
    if accepted_work:
        journal_readable = journal_error is None
        records, _ = calc_records(raw_records) if journal_readable else ([], set())
        section = hw_work_stats.report(hw_run.jobs_root(), start=cutoff, until=now, follow_up=follow_up,
                                       repo=repo, records=records, pr_observations=pr_observations,
                                       lookup_prs=lookup_prs)
        section["coverage"]["merge_journal_readable"] = journal_readable
        data["accepted_work"] = section
    text = json.dumps(data, ensure_ascii=False, indent=1) if as_json else render_report(data)
    if accepted_work and not as_json:
        text += "\n\n" + hw_work_stats.render(data["accepted_work"])
    if out:
        Path(out).write_text(text + "\n", encoding="utf-8")
        return
    print(text)


# --- вердикты ревью -----------------------------------------------------------------------------


def _job_receipts(job: Path) -> tuple[dict, dict]:
    def read(path: Path) -> dict:
        try:
            handle, size = _read_small(path, 1024 * 1024)
            with handle:
                value = json.loads(handle.read(size))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, RecursionError):
            return {}

    return read(job / "result.json"), read(job / "request.json")


def _safe_field(value) -> str | None:
    """Поле ключа из квитанции (S1): только строка ^[A-Za-z0-9._/:#-]{1,96}$ (C3),
    иначе None — переводы строк, ESC и произвольные тексты в хранилище не попадают."""
    return value if isinstance(value, str) and SAFE_FIELD_RE.fullmatch(value) else None


def _roster_entries() -> list[dict]:
    """Записи текущего roster для проверки связки."""
    try:
        data = _expand_roster(yaml.safe_load(roster_path().read_text(encoding="utf-8")) or {})
    except (OSError, yaml.YAMLError) as exc:
        raise ScoresError("roster не читается — оценку не записать") from exc
    return data.get("models") or []


REVIEW_SOURCE = "review"  # вердикт маршрута ревью (--reviews), не человек и не сверка с PR
PR_SOURCE = "pr_merge"  # свёртка со слитым PR — файл решения + журнал (#663 v2)
MANUAL_SOURCE = None  # ручной `hw-run score`: поля source у записи нет
FULL_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # head_end задания — git-SHA или sha256


def decision_path(job_id: str) -> Path:
    """Файл решения по заданию рядом с scores.jsonl (#663 v2): {job_id}.json."""
    return scores_path().parent / f"{job_id}.json"


def _read_decision_file(path: Path) -> dict:
    """Запись решения из файла; битое — ValueError."""
    handle, size = _read_small(path, 64 * 1024)
    with handle:
        record = json.loads(handle.read(size).decode("utf-8", errors="strict"))
    if not _well_formed(record) or record.get("kind") != "verdict":
        raise ValueError("not a verdict record")
    return record


def _is_decision_source(record: dict) -> bool:
    """Решение по заданию — ручной score или ревью, не факт о PR."""
    return record.get("kind") == "verdict" and record.get("source") in (None, REVIEW_SOURCE)


def _legacy_verdict_record(job_id: str, records: list[dict]) -> dict | None:
    """Последняя запись-решение по заданию в журнале (без файла решения)."""
    found = None
    for record in records:
        if record.get("job_id") == job_id and _is_decision_source(record):
            found = record
    return found


def _decision_path_present(path: Path) -> bool:
    """На месте файла решения есть запись в ФС (обычный файл, FIFO, симлинк, каталог).
    Отсутствие (FileNotFoundError) — False; прочие OSError считаем присутствием, чтобы
    битый/необычный узел не притворялся отсутствующим файлом (#754)."""
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def effective_verdict(job_id: str, records: list[dict]) -> dict | None:
    """Решение по заданию: файл решения, иначе запись журнала (#663 v2). Битый или
    необычный файл (FIFO, симлинк, каталог) — ScoresError, к журналу не откатываемся."""
    path = decision_path(job_id)
    if _decision_path_present(path):
        try:
            record = _read_decision_file(path)
        except (OSError, ValueError, RecursionError) as exc:
            raise ScoresError(f"файл решения задания {job_id} повреждён") from exc
        if _is_decision_source(record):
            return record
    return _legacy_verdict_record(job_id, records)


def _pr_merge_decision(job_id: str, records: list[dict]) -> dict | None:
    """Сверка PR (pr_merge): файл решения или запись журнала — не смешивается с
    effective_verdict (ручной score / ревью)."""
    path = decision_path(job_id)
    if path.is_file():
        try:
            record = _read_decision_file(path)
        except (OSError, ValueError, RecursionError):
            return None
        if record.get("source") == PR_SOURCE:
            return record
    for record in records:
        if (record.get("kind") == "verdict" and record.get("job_id") == job_id
                and record.get("source") == PR_SOURCE):
            return record
    return None


def _clear_pr_merge_decision_file(job_id: str) -> None:
    """Ревью и ручной score заменяют прежний файл pr_merge (#663 v2)."""
    path = decision_path(job_id)
    if not path.is_file():
        return
    try:
        record = _read_decision_file(path)
    except (OSError, ValueError, RecursionError):
        return
    if record.get("source") == PR_SOURCE:
        try:
            path.unlink()
        except OSError:
            pass


def _combo_quality_verdicts(items: list[dict], records: list[dict]) -> list[dict]:
    """Вердикты связки для доли принятых: по одному effective_verdict на задание (#663 v2)."""
    import hw_run  # лениво: проверка id задания

    jobs = {r["job_id"] for r in items if r.get("kind") in ("run", "verdict")
            and isinstance(r.get("job_id"), str) and hw_run.SAFE_ID_RE.fullmatch(r["job_id"])}
    out = []
    for job_id in jobs:
        ev = effective_verdict(job_id, records)
        if ev is not None and ev.get("source") != "pr_sequence":
            out.append(ev)
    return out


def _already_recorded(job_id: str, record: dict) -> str:
    """Описание уже записанного вердикта: слово и происхождение."""
    source = record.get("source")
    if source == REVIEW_SOURCE:
        origin = "review" + (f" на head_end {record['sha'][:7]}" if isinstance(record.get("sha"), str) else "")
    elif source is None:
        origin = "ручной score"
    else:
        origin = f"source {source}"
    return f"{record.get('verdict')!r} ({origin})"


def _verdict_record(key: dict, verdict: str, owner: str | None = None, chain: str | None = None,
                    source: str | None = None, sha: str | None = None) -> dict:
    """Строка журнала kind: verdict с готовым ключом (verdict_key)."""
    return {
        "ts": time.time(),
        "kind": "verdict",
        "job_id": key["job_id"],
        "chain": chain,
        "repo": key["repo"],
        "agent": key["agent"],
        "model": key["model"],
        "effort": key["effort"],
        "task_type": key["task_type"],
        "work_kind": key["work_kind"],
        **({"school": key["school"]} if key.get("school") else {}),
        "verdict": verdict,
        "owner": owner,
        **({"source": source} if source is not None else {}),
        **({"sha": sha} if sha is not None else {}),
    }


def _publish_decision_file(path: Path, record: dict) -> bool:
    """Атомарная публикация файла решения: tmp + os.link; EEXIST — уже решено."""
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.stat().st_mode & 0o777 != 0o700:
        raise OSError(errno.EACCES, "scores directory is not 0700")
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        os.link(tmp, path)
    except FileExistsError:
        return False
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return True


def _read_journal_full(fd: int) -> list[dict]:
    """Весь журнал под блокировкой scores (не хвост stats)."""
    size = os.fstat(fd).st_size
    os.lseek(fd, 0, os.SEEK_SET)
    raw = os.read(fd, size) if size else b""
    records = []
    for line in raw.splitlines():
        if not line or len(line) > LINE_LIMIT_BYTES:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and _well_formed(row):
            records.append(row)
    return records


def _append_journal_locked(fd: int, record: dict) -> bool:
    """Дописать строку журнала при уже удержанной блокировке fd."""
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        _write_all_under_lock(fd, line)
    except OSError:
        return False
    return True


def claim_verdict(key: dict, verdict: str, *, owner: str | None = None, chain: str | None = None,
                  source: str | None = None, sha: str | None = None,
                  lock_wait_s: float = LOCK_WAIT_S) -> dict:
    """Единственная точка записи решения (#663 v2): под flock scores читается весь журнал;
    если решение уже есть (файл или запись журнала) — {record: None, closed: …}.
    Иначе публикуется файл {job_id}.json, затем (сбой допустим) строка журнала.
    Битый файл решения — ScoresError."""
    job_id = key["job_id"]
    path = scores_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_fd = _open_private_directory(path.parent)
    record = _verdict_record(key, verdict, owner=owner, chain=chain, source=source, sha=sha)
    decision = decision_path(job_id)
    try:
        fd = os.open(
            path.name,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise ScoresError("хранилище оценок не принимает запись")
        _lock_exclusive(fd, lock_wait_s)
        try:
            records = _read_journal_full(fd)
            existing = effective_verdict(job_id, records)
            if existing is not None:
                return {"record": None, "closed": _already_recorded(job_id, existing), "journaled": False}
            if source == "pr_sequence":
                if any(r.get("kind") == "verdict" and r.get("job_id") == job_id
                       and r.get("source") == source for r in records):
                    return {"record": None, "closed": f"запись {source!r} уже есть", "journaled": False}
                journaled = _append_journal_locked(fd, record)
                if not journaled:
                    raise ScoresError("хранилище оценок не принимает запись")
                return {"record": record, "closed": None, "journaled": journaled}
            if source == PR_SOURCE:
                closed = _pr_merge_decision(job_id, records)
                if closed is not None:
                    return {"record": None, "closed": _already_recorded(job_id, closed), "journaled": False}
                try:
                    published = _publish_decision_file(decision, record)
                except OSError as exc:
                    raise ScoresError("каталог хранилища не принимает файл решения") from exc
                if not published:
                    found = _pr_merge_decision(job_id, records)
                    if found is not None:
                        return {"record": None, "closed": _already_recorded(job_id, found), "journaled": False}
                    raise ScoresError(f"файл решения задания {job_id} повреждён")
                journaled = _append_journal_locked(fd, record)
                return {"record": record, "closed": None, "journaled": journaled}
            _clear_pr_merge_decision_file(job_id)
            try:
                published = _publish_decision_file(decision, record)
            except OSError as exc:
                raise ScoresError("каталог хранилища не принимает файл решения") from exc
            if not published:
                try:
                    found = _read_decision_file(decision)
                except (OSError, ValueError, RecursionError) as exc:
                    raise ScoresError(f"файл решения задания {job_id} повреждён") from exc
                return {"record": None, "closed": _already_recorded(job_id, found), "journaled": False}
            journaled = _append_journal_locked(fd, record)
            return {"record": record, "closed": None, "journaled": journaled}
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except ScoresError:
        raise
    except OSError as exc:
        raise ScoresError("хранилище оценок не принимает запись") from exc
    finally:
        os.close(fd)


def _sha_prefix_ok(head_end: str, given: str) -> bool:
    if len(given) < 7:
        return False
    return head_end == given or head_end.startswith(given) or given.startswith(head_end)


def _mentions_sha_line(raw: str) -> bool:
    """В ответе есть строка SHA (даже не по грамматике) — отдельный fallback без SHA нельзя."""
    return any(line.strip().upper().startswith("SHA:") for line in raw.splitlines())


def _named_answer_sha(raw: str) -> str | None:
    """SHA второй строки ответа ревьюера по грамматике hw_verdict (если есть)."""
    import hw_verdict  # лениво: грамматика ответа ревьюера

    loose_sha = re.compile(r"^SHA:\s*([0-9a-f]{7,64})$", re.IGNORECASE)
    for index, line in enumerate(raw.splitlines()):
        if not hw_verdict.HEAD_RE.fullmatch(line.strip()):
            continue
        for rest in raw.splitlines()[index + 1:]:
            if not rest.strip():
                continue
            match = hw_verdict.GRAMMAR_SHA_RE.fullmatch(rest.rstrip("\n"))
            if match:
                return match.group(2) or match.group(3)
            loose = loose_sha.fullmatch(rest.strip())
            if loose:
                return loose.group(1)
            break
    return None


def _reviewer_answer_verdict(answer: object, head_end: str) -> tuple[str | None, str | None]:
    """Разбор ответа ревьюера — hw_verdict.parse_verdict; без дублирующего парсера (#663 v2)."""
    import hw_verdict  # лениво: общий разбор ответа ревьюера

    note = "вердикт ревьюера не разобран — вердикт не записан"
    if not isinstance(answer, str):
        return None, note
    stripped = answer.strip()
    if stripped.startswith("{"):
        return None, note
    named = _named_answer_sha(answer)
    if _mentions_sha_line(answer) and named is None:
        return None, note
    if named is not None and not _sha_prefix_ok(head_end, named):
        return None, note
    if "```" not in answer and "~~~" not in answer:
        plain = hw_verdict.text_verdict(answer)
        if plain in hw_verdict.ACCEPTING:
            return "accept", None
        if plain == hw_verdict.RETURNED:
            return "return", None
    try:
        parsed = hw_verdict.parse_verdict(answer, None, strict=False)
    except hw_verdict.VerdictError:
        return None, note
    word = parsed["verdict"]
    if word in hw_verdict.ACCEPTING:
        return "accept", None
    if word == hw_verdict.RETURNED:
        return "return", None
    return None, note


def cmd_score(job_id: str, verdict: str, owner: str | None = None, chain: str | None = None) -> dict:
    """hw-run score JOB --verdict accept|return [--owner good|bad] [--chain ID]: записать
    вердикт — файл verdict.json в папке задания и запись kind: verdict с ключом из
    result.json/request.json (publish_verdict, тот же механизм, что у маршрута ревью). Ничего не
    запускает. agent/model из квитанции принимаются только по регулярке C3 и только если есть
    в текущем roster, effort — из уровней hw_run (S1); иначе отказ с кодом 2. У задания уже
    есть вердикт ревью или ручной score (файл или запись в любой точке хвоста журнала) — отказ
    с причиной, не молчаливая вторая запись (#663); факт о PR (pr_merge) вердиктом не считается
    и не мешает. Сбой хранилища после публикации файла — не отказ: вердикт записан файлом,
    запись журнала внесёт ближайшая свёртка."""
    import hw_run  # лениво: корень заданий и проверка идентификаторов — hw-run

    if not hw_run.SAFE_ID_RE.fullmatch(job_id or ""):
        raise ScoresError("id задания имеет недопустимые символы")
    if chain is not None and not hw_run.SAFE_ID_RE.fullmatch(chain):
        raise ScoresError("id цепочки имеет недопустимые символы")
    job = hw_run.jobs_root() / job_id
    key = verdict_key(job)
    outcome = claim_verdict(key, verdict, owner=owner, chain=chain)
    if outcome["record"] is None:
        raise ScoresError(f"у задания {job_id} уже записан вердикт {outcome['closed']} — второй не пишется")
    return outcome["record"]


def _receipt_conflict(result: dict, request: dict, fields) -> str | None:
    """Поле, в котором квитанции задания расходятся (оно есть в обеих и значения разные), иначе None:
    одно правило для ключа вердикта и для автора правки."""
    return next((field for field in fields
                 if field in result and field in request and result[field] != request[field]), None)


def _receipt_switch_models(result: dict, reviewed_job_id: str) -> list[str]:
    """Все модели, участвовавшие в сменах задания (switched_from и записи model_switches)."""
    found: list[str] = []
    if "switched_from" in result and result["switched_from"] is not None:
        switched_from = _safe_field(result["switched_from"])
        if switched_from is None:
            raise ScoresError(f"switched_from квитанции задания {reviewed_job_id} не разобран — "
                              "модели автора не определить")
        found.append(switched_from)
    if "model_switches" in result and result["model_switches"] is not None:
        switches = result["model_switches"]
        if not isinstance(switches, list):
            raise ScoresError(f"model_switches квитанции задания {reviewed_job_id} не список — "
                              "модели автора не определить")
        for item in switches:
            if not isinstance(item, dict):
                raise ScoresError(f"запись model_switches задания {reviewed_job_id} не объект — "
                                  "модели автора не определить")
            for field in ("from", "to"):
                if field in item and item[field] is not None:
                    value = _safe_field(item[field])
                    if value is None:
                        raise ScoresError(f"поле {field} в model_switches задания {reviewed_job_id} "
                                          "не разобрано — модели автора не определить")
                    found.append(value)
            plan = item.get("plan")
            if isinstance(plan, dict):
                for field in ("resolved_model_id", "model_key"):
                    if field in plan and plan[field] is not None:
                        value = _safe_field(plan[field])
                        if value is None:
                            raise ScoresError(f"поле plan.{field} в model_switches задания {reviewed_job_id} "
                                              "не разобрано — модели автора не определить")
                        found.append(value)
    return found


def _read_receipt_strict(path: Path, label: str, reviewed_job_id: str) -> dict:
    """Строгое чтение одной квитанции: ошибка чтения, симлинк, не-объект или пустой словарь — ScoresError."""
    try:
        handle, size = _read_small(path, 1024 * 1024)
        with handle:
            value = json.loads(handle.read(size))
    except (OSError, ValueError, RecursionError) as exc:
        raise ScoresError(f"квитанция {label} задания {reviewed_job_id} не читается — "
                          "автора и риск правки не определить") from exc
    if not isinstance(value, dict) or not value:
        raise ScoresError(f"квитанция {label} задания {reviewed_job_id} не читается — "
                          "автора и риск правки не определить")
    return value


def _receipt_substituted_author(
    receipt: dict, label: str, reviewed_job_id: str, fallback_agent: str | None,
) -> tuple[tuple[str, tuple[str, ...], bool] | None, list[str]]:
    """Разобрать substituted_from одной квитанции: (запись автора, модели) или (None, [])."""
    if "substituted_from" not in receipt or receipt["substituted_from"] is None:
        return None, []
    sub = receipt["substituted_from"]
    if not isinstance(sub, dict) or not sub:
        raise ScoresError(f"substituted_from квитанции {label} задания {reviewed_job_id} не разобран — "
                          "модели автора не определить")
    sub_agent = None
    if "agent" in sub and sub["agent"] is not None:
        sub_agent = _safe_field(sub["agent"])
        if sub_agent is None:
            raise ScoresError(f"поле substituted_from.agent квитанции {label} задания {reviewed_job_id} "
                              "не разобрано — автора правки не определить")
    sub_models: list[str] = []
    for field in ("resolved_model_id", "model_key", "model"):
        if field in sub and sub[field] is not None:
            value = _safe_field(sub[field])
            if value is None:
                raise ScoresError(f"поле substituted_from.{field} квитанции {label} задания "
                                  f"{reviewed_job_id} не разобрано — модели автора не определить")
            sub_models.append(value)
    eff_agent = sub_agent or fallback_agent
    if eff_agent is None or (sub_agent is None and not sub_models):
        raise ScoresError(f"substituted_from квитанции {label} задания {reviewed_job_id} неполное — "
                          "автора правки не определить")
    return (eff_agent, tuple(dict.fromkeys(sub_models)), False), sub_models


def _extract_receipt_authors(
    receipt: dict, label: str, reviewed_job_id: str, fallback_agent: str | None = None,
) -> tuple[str | None, list[str], bool, list[tuple[str, tuple[str, ...], bool]], list[str]]:
    """Извлечь автора, модели, признак смены и substituted_from из одной квитанции."""
    agent = None
    if "agent" in receipt and receipt["agent"] is not None:
        agent = _safe_field(receipt["agent"])
        if agent is None:
            raise ScoresError(f"поле agent квитанции {label} задания {reviewed_job_id} не разобрано — "
                              "автора правки не определить")
    else:
        agent = fallback_agent
    models: list[str] = []
    for field in ("resolved_model_id", "model_key"):
        if field in receipt and receipt[field] is not None:
            value = _safe_field(receipt[field])
            if value is None:
                raise ScoresError(f"поле {field} квитанции {label} задания {reviewed_job_id} не разобрано — "
                                  "модели автора не определить")
            models.append(value)
    switch_models = _receipt_switch_models(receipt, reviewed_job_id)
    sub_entry, sub_models = _receipt_substituted_author(receipt, label, reviewed_job_id, agent)
    return agent, [*models, *switch_models], bool(switch_models), ([sub_entry] if sub_entry else []), sub_models


def _job_authors(job: Path, reviewed_job_id: str) -> tuple[dict, dict, dict]:
    """Собрать все квитанции задания и объединить авторов и модели из каждой (круг 9 #671).

    Обходит папку задания: итоговые result.json и request.json (если есть), каждую папку попытки
    attempt*/result.json и attempt*/request.json (если есть), поля switched_from, model_switches и
    substituted_from в каждой квитанции. Нечитаемая квитанция или папка попытки — отказ (ScoresError).

    Места записи квитанций в tools/hw-run/hw_run.py (git grep -n 'result.json' -- tools/hw-run/hw_run.py):
    - hw_run.write_result (job / "result.json", line 3098) — вызывается из _finish_first_attempt (3155),
      _run_task_once при отмене до запуска (4141) и штатном завершении (4478), _launch_failed (4769,
      включая _abandoned_new_job, 4805) и _recovered_result (4914);
    - hw_run._run_task (attempt-1 / "result.json", line 3273) — перед автоповтором (premature_finish,
      замена по квоте monthly_retry);
    - hw_run._move_attempt (attempt-N / "result.json", lines 3113-3116) — перенос квитанции попытки N;
    - hw_run._run_task_once (job / "request.json", lines 4070, 4092, 4255) — исходный запрос, обновление
      при повторе/замене и при живой смене модели."""
    if not os.path.lexists(job / "result.json"):
        raise ScoresError(f"задание {reviewed_job_id} не завершилось — вердикт не к чему записать")
    result = _read_receipt_strict(job / "result.json", "result.json", reviewed_job_id)
    request = (_read_receipt_strict(job / "request.json", "request.json", reviewed_job_id)
               if os.path.lexists(job / "request.json") else {})
    conflict = _receipt_conflict(result, request, ("agent", "model_key", "resolved_model_id"))
    if conflict is not None:
        raise ScoresError(f"квитанции задания {reviewed_job_id} расходятся в поле {conflict} — "
                          "автора правки не определить")

    r_agent, r_models, r_switched, r_subs, r_sub_models = _extract_receipt_authors(
        result, "result.json", reviewed_job_id)
    q_agent, q_models, q_switched, q_subs, q_sub_models = (
        _extract_receipt_authors(request, "request.json", reviewed_job_id)
        if request else (None, [], False, [], []))
    root_author = r_agent or q_agent
    root_models = tuple(dict.fromkeys([*r_models, *q_models]))
    if root_author is None or not root_models:
        raise ScoresError(f"в квитанции задания {reviewed_job_id} нет "
                          f"{'агента-автора (agent)' if root_author is None else 'модели автора'} — независимость "
                          "ревьюера не проверить (ADR 0002)")
    root_switched = r_switched or q_switched

    try:
        children = sorted(job.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        raise ScoresError(f"папка задания {reviewed_job_id} не читается — автора правки не определить") from exc

    entries: list[tuple[str, tuple[str, ...], bool]] = [
        (root_author, root_models, root_switched),
        *r_subs,
        *q_subs,
    ]
    all_models: list[str] = [*root_models, *r_sub_models, *q_sub_models]
    all_authors: list[str] = [root_author, *(a for a, _, _ in (*r_subs, *q_subs))]
    any_switched = root_switched

    for entry in children:
        if not entry.name.startswith("attempt"):
            continue
        if entry.is_symlink() or not entry.is_dir():
            raise ScoresError(f"квитанция попытки {entry.name} задания {reviewed_job_id} не читается — "
                              "автора правки не определить")
        try:
            names = set(os.listdir(entry))
        except OSError as exc:
            raise ScoresError(f"папка попытки {entry.name} задания {reviewed_job_id} не читается — "
                              "автора правки не определить") from exc
        found_receipt = False
        for name in ("result.json", "request.json"):
            if name not in names:
                continue
            found_receipt = True
            label = f"{entry.name}/{name}"
            receipt = _read_receipt_strict(entry / name, label, reviewed_job_id)
            att_agent, att_models, att_switched, att_subs, att_sub_models = _extract_receipt_authors(
                receipt, label, reviewed_job_id)
            if att_agent is None and not att_models and not att_subs:
                raise ScoresError(f"в квитанции {label} задания {reviewed_job_id} нет агента и модели — "
                                  "независимость ревьюера не проверить (ADR 0002)")
            eff_agent = att_agent or root_author
            entries.append((eff_agent, tuple(dict.fromkeys(att_models)), att_switched))
            entries.extend(att_subs)
            all_models.extend(att_models)
            all_models.extend(att_sub_models)
            all_authors.append(eff_agent)
            all_authors.extend(a for a, _, _ in att_subs)
            any_switched = any_switched or att_switched
        if not found_receipt:
            raise ScoresError(f"в папке попытки {entry.name} задания {reviewed_job_id} нет квитанции — "
                              "автора правки не определить")

    # Если для одного (агента, признака смены) есть записи с моделями (например, attempt-1/result.json
    # и attempt-1/request.json), их модели объединяются; запись без моделей (например, launch_error
    # без model_key) остаётся консервативной (None).
    merged_entries: list[tuple[str, tuple[str, ...], bool]] = []
    by_key: dict[tuple[str, bool], list[str]] = {}
    empty_keys: set[tuple[str, bool]] = set()
    order: list[tuple[str, bool, bool]] = []
    for agent_id, model_tuple, sw in entries:
        key = (agent_id, sw)
        if not model_tuple:
            if key not in empty_keys:
                empty_keys.add(key)
                order.append((agent_id, sw, True))
        else:
            if key not in by_key:
                by_key[key] = []
                order.append((agent_id, sw, False))
            by_key[key].extend(model_tuple)
    for agent_id, sw, is_empty in order:
        if is_empty:
            merged_entries.append((agent_id, (), sw))
        else:
            merged_entries.append((agent_id, tuple(dict.fromkeys(by_key[(agent_id, sw)])), sw))

    unique_models = tuple(dict.fromkeys(all_models))
    unique_authors = tuple(dict.fromkeys(all_authors))
    return result, request, {
        "author": root_author,
        "authors": unique_authors,
        "author_model": unique_models[0],
        "author_models": unique_models,
        "author_entries": tuple(merged_entries),
        "switched": any_switched,
    }


def receipt_task_id(request: dict, result: dict) -> str | None:
    """An explicit task ID from the same job, never a label, branch or an inconsistent pair."""
    import hw_run

    values = [row["task_id"] for row in (request, result) if row.get("task_id") is not None]
    if values and all(isinstance(value, str) and hw_run.TASK_ID_RE.fullmatch(value)
                      and value == values[0] for value in values):
        return values[0]
    return None


def review_target(reviewed_job_id: str) -> dict:
    """Цель --reviews — задание-правка, к которому ревью допишет вердикт (#663, находка 1 ревью):
    каталог существует, задание завершилось (result.json), mode implementation — ревью-задание
    целью не бывает, значит и само ревью не может оценить себя; head_end — полный hex-SHA, к
    которому привязывается вердикт. Отказ — ScoresError: hw-run отказывает до папки задания и
    запуска ревью, сама запись в этом случае ничего не пишет. Путь копии, remote и корневой
    коммит идентичностью не служат (круг 4: ломали shallow-клоны и удалённые worktree).
    Возвращает {job_id, head_end, dirty, author, authors, author_model, author_models,
    author_entries, switched, risks}:
    dirty — снимок git status на конце задания из его result.json (check.dirty итога объявленной
    проверки, круг 4б): False — копия чистая, True — грязная, None — снимка нет (без проверки,
    --no-check, старая квитанция, отказ git). Это не отказ цели: условие записи проверяет
    record_review_verdict, причиной в итоге ревью.

    author, authors, author_model, author_models, author_entries, switched, risks (#671, круги 7–9) —
    авторы правки по всем квитанциям папки задания (_job_authors): итоговые result.json/request.json,
    все квитанции попыток attempt*/result.json и request.json, switched_from, model_switches и
    substituted_from. Квитанции, расходящиеся в агенте или модели, нечитаемая/битая квитанция любой
    попытки, квитанция без автора или без модели, битые поля смен/подмены и нераспознанный риск —
    отказ: независимость ревьюера не проверить (ADR 0002), тихим пропуском проверки это не становится."""
    import hw_run  # лениво: корень заданий и проверка идентификаторов — hw-run

    if not hw_run.SAFE_ID_RE.fullmatch(reviewed_job_id or ""):
        raise ScoresError("id задания имеет недопустимые символы")
    job = hw_run.jobs_root() / reviewed_job_id
    if not job.is_dir():
        raise ScoresError(f"задания {reviewed_job_id} нет — вердикт не к кому записать")
    result, request, collected = _job_authors(job, reviewed_job_id)
    if result.get("mode") != "implementation":
        raise ScoresError(f"задание {reviewed_job_id} — не задание-правка (mode {result.get('mode')!r}): "
                          "вердикт ревью пишется только к заданию-правке")
    head_end = result.get("head_end")
    if not isinstance(head_end, str) or not FULL_SHA_RE.fullmatch(head_end):
        raise ScoresError(f"у задания {reviewed_job_id} нет head_end — вердикт не к чему привязать")
    check = result.get("check")
    dirty = check.get("dirty") if isinstance(check, dict) else None
    risks = request.get("review_risk", [])
    if not isinstance(risks, list):
        raise ScoresError(f"review_risk квитанции задания {reviewed_job_id} не список — риск правки "
                          "не определить")
    return {"job_id": reviewed_job_id, "head_end": head_end, "dirty": dirty,
            **collected, "risks": risks}


def record_review_verdict(reviewed_job_id: str, review_result: dict,
                          lock_wait_s: float = LOCK_WAIT_S) -> dict:
    """Вердикт ревью-задания (--reviews JOB) к проверенному заданию-правке, без ручного
    шага (#663): слово из ответа ревьюера записывается файлом verdict-<head_end>.json в папке
    цели и записью kind: verdict с source: review (publish_verdict — тот же механизм, что у
    ручного score).

    - цель — задание-правка с head_end (review_target); путь, remote и корневой коммит копии
      идентичностью не служат (круг 4);
    - правило привязки одно, по квитанциям, без живого git: полный SHA head_start ревью-задания
      (HEAD его копии на старте) равен head_end цели — ревью смотрело тот коммит; иначе вердикта
      нет, с причиной. SHA в ответе, если назван, — тот же head_end (_reviewer_answer_verdict);
    - два условия записи (круг 4б, оговорка ревьюера Codex), тоже по квитанциям: head_end
      ревью-задания равен его head_start — HEAD копии ревью не менялся за время ревью, иначе
      ревью могло смотреть не тот коммит к концу; рабочая копия цели на момент head_end чистая —
      check.dirty в result.json цели ровно False (True — грязная; нет поля или не логическое,
      в том числе None — снимка нет). Иначе вердикта нет, с причиной в итоге ревью. Форк с тем же
      SHA — принятый риск: вердикт удостоверяет коммит, а не репозиторий;
    - один вердикт на ключ (задание, head_end): повторное ревью того же head_end видит файл и
      ничего не пишет (в итоге примечание «уже записан», слово ревьюера видно); другой head_end —
      новый круг цепочки. Ручной score закрывает задание целиком; pr_merge — факт о PR, не мешает.

    Ревью не завершилось или вердикт не разобран — записи нет: задание остаётся без вердикта,
    stats это показывает. Сбой хранилища после публикации файла — примечание в итоге ревью, вердикт
    опубликован файлом, запись внесёт свёртка. Ничего не запускает."""
    import hw_run  # лениво: корень заданий и проверка идентификаторов — hw-run

    try:
        target = review_target(reviewed_job_id)
    except ScoresError as exc:
        return {"review_verdict": None, "review_verdict_note": f"вердикт не записан: {exc}"}
    if review_result.get("status") != "ok":
        return {"review_verdict": None, "review_verdict_note": "ревью не завершилось — вердикт не записан"}
    head_end = target["head_end"]
    saw = review_result.get("head_start")  # HEAD копии ревью из квитанции ревью-задания
    if not isinstance(saw, str) or saw != head_end:
        seen = f"{saw[:7]}" if isinstance(saw, str) and saw else "не записан"
        return {"review_verdict": None,
                "review_verdict_note": f"HEAD ревью ({seen}) не совпадает с head_end {head_end[:7]} задания — "
                                        "вердикт не записан"}
    end = review_result.get("head_end")  # HEAD копии ревью после задания
    if not isinstance(end, str) or end != saw:
        seen_end = f"{end[:7]}" if isinstance(end, str) and end else "не записан"
        return {"review_verdict": None,
                "review_verdict_note": f"HEAD копии ревью на конце ревью ({seen_end}) не совпадает с head_start "
                                        f"({saw[:7]}) — вердикт не записан"}
    if target["dirty"] is not False:  # True — грязная; None или не логическое — снимка нет
        state = ("грязная" if target["dirty"] is True
                 else "неизвестна: снимок git status на конце задания (check.dirty) не записан")
        return {"review_verdict": None,
                "review_verdict_note": f"рабочая копия задания-цели на head_end {head_end[:7]} {state} — "
                                        "вердикт не записан"}
    verdict, note = _reviewer_answer_verdict(review_result.get("answer"), head_end)
    if verdict is None:
        return {"review_verdict": None, "review_verdict_note": note}
    try:
        key = verdict_key(hw_run.jobs_root() / reviewed_job_id)
        outcome = claim_verdict(key, verdict, source=REVIEW_SOURCE, sha=head_end, lock_wait_s=lock_wait_s)
    except ScoresError as exc:
        return {"review_verdict": None, "review_verdict_note": f"вердикт не записан: {exc}"}
    if outcome["record"] is None:  # файл уже есть — второй вердикт с тем же ключом не пишем
        return {"review_verdict": verdict,
                "review_verdict_note": f"вердикт к заданию уже записан ({outcome['closed']}) — повторно не записан"}
    if not outcome["journaled"]:
        return {"review_verdict": verdict,
                "review_verdict_note": "решение записано файлом, но строка журнала не дописана "
                                        "(хранилище не принимает запись)"}
    return {"review_verdict": verdict}


def verdict_key(job: Path) -> dict:
    """Ключ вердикта задания из result.json/request.json — один путь для ручного `score`,
    маршрута ревью и свёртки с merged PR (`score --reconcile`). agent/model из квитанций
    принимаются только по регулярке C3 и только если есть в текущем roster, effort — из уровней
    hw_run (S1); иначе ScoresError и ничего не записано. repo — метка из квитанции (receipt_repo).
    Возвращает поля записи без verdict/owner/chain/source/sha/ts. Ничего не запускает."""
    import hw_run  # лениво: уровни задания — hw_run.resolve_plan (цикл импортов разорван)

    result, request = _job_receipts(job)
    if not result and not request:
        raise ScoresError("у задания нет ни result.json, ни request.json — ключ оценки не взять")
    conflict = _receipt_conflict(result, request,
                                 ("agent", "model_key", "requested_model", "resolved_model_id", "effort"))
    if conflict is not None:
        raise ScoresError(f"квитанции расходятся в поле {conflict} — оценка не записана")
    if "mode" in result and "task_mode" in request and result["mode"] != request["task_mode"]:
        raise ScoresError("квитанции расходятся в типе запуска — оценка не записана")
    source = {**request, **result}
    agent = _safe_field(source.get("agent"))
    model = _safe_field(source.get("model_key"))
    if (model is None or ("model_key" not in result and result.get("resolved_model_id"))) and agent is not None:
        actual = _safe_field(source.get("resolved_model_id"))
        matches = []
        for entry in _roster_entries():
            if not isinstance(entry, dict) or entry.get("id") != agent:
                continue
            for key, spec in ((entry.get("hw_run") or {}).get("models") or {}).items():
                if isinstance(spec, dict) and actual and actual in {spec.get("id", key), *((spec.get("efforts") or {}).values())}:
                    matches.append(key)
        if len(matches) != 1:
            raise ScoresError("фактическая модель квитанции не определена однозначно — оценка не записана")
        recovered = _safe_field(matches[0])
        if model is not None and model != recovered:
            raise ScoresError("ключ модели расходится с фактической моделью — оценка не записана")
        model = recovered
    entries = _roster_entries()
    specs = [((entry.get("hw_run") or {}).get("models") or {}).get(model)
             for entry in entries if isinstance(entry, dict) and entry.get("id") == agent]
    effort = source.get("effort")
    if not effort and agent and model and any(isinstance(spec, dict) and spec.get("efforts") for spec in specs):
        try:
            effort = hw_run.resolve_plan(agent, model)["requested_effort"]
        except hw_run.HwRunError as exc:
            raise ScoresError("уровень задания не определить — оценка не записана") from exc
        if effort is None:
            raise ScoresError("уровень задания не определить — оценка не записана")
    if effort is not None and (not isinstance(effort, str) or effort not in _effort_order()):
        raise ScoresError("уровень задания в квитанции не распознан — оценка не записана")
    if agent is None or model is None:
        raise ScoresError("в квитанции нет корректных agent/model — оценка не записана")
    requested = source.get("requested_model")
    origin = source.get("substituted_from")
    requested_agent = origin.get("agent") if isinstance(origin, dict) else agent
    if requested is not None and (_safe_field(requested) is None or not any(
        isinstance(entry, dict) and entry.get("id") == requested_agent
        and requested in ((entry.get("hw_run") or {}).get("models") or {})
        for entry in entries
    )):
        raise ScoresError("запрошенной модели нет у агента в roster — оценка не записана")
    if not any(isinstance(spec, dict) and (effort is None or effort in (spec.get("efforts") or {}))
               for spec in specs):
        raise ScoresError("связки agent/model/effort нет в текущем roster — оценка не записана")
    actual = source.get("resolved_model_id")
    if actual is not None:
        matches = [entry for entry in entries if isinstance(entry, dict) and entry.get("id") == agent]
        if not any(
            actual == ((spec.get("efforts") or {}).get(effort) if effort is not None and (entry.get("hw_run") or {}).get("cli") in ("agy", "cursor-agent")
                       else spec.get("id", model))
            for entry in matches
            for spec in [((entry.get("hw_run") or {}).get("models") or {}).get(model)]
            if isinstance(spec, dict)
        ):
            raise ScoresError("модель и уровень квитанции противоречат roster — оценка не записана")
    runs = [r for r in read_records() if r.get("kind") == "run" and r.get("job_id") == job.name]
    task_type = runs[-1].get("task_type") if runs else result.get("task_type")
    if task_type not in TASK_TYPES:
        raise ScoresError("тип задания не определить — оценка не записана")
    kind = source.get("work_kind")
    if kind not in WORK_KINDS:  # битый вид квитанции не побеждает заявленный в запросе (#680)
        kind = request.get("work_kind")
    return {
        "job_id": job.name,
        "repo": receipt_repo(source, request["workdir"]) if request.get("workdir") else "unknown",
        "agent": agent,
        "model": model,
        "effort": effort,
        "task_type": task_type,
        # вид работы — из квитанций; битый — из запроса; старая квитанция без поля — из типа (#662, #680)
        "work_kind": kind if kind in WORK_KINDS else TYPE_WORK_KIND[task_type],
        # школа задания — с вердиктом, чтобы качество считалось по школам; у квитанций до школ
        # поля нет (preset — его прежнее имя), тогда его нет и у вердикта
        "school": _safe_field(source.get("school")) or _safe_field(source.get("preset")),
    }


# --- свёртка вердиктов с merged PR (аудит П6) ---------------------------------------------------
#
# Вердикт — независимый факт «PR ветки слит в main после CI и ревью», а не самооценка
# процесса: status=ok приёмкой не бывает (post-check бывал красным при ok). Читает только
# квитанции заданий, текст .git/config рабочей копии и gh pr list; пишет через verdict_key,
# _verdict_record и _journal_verdict — тот же путь, что ручной score и маршрут ревью, с полем
# source и без файла в папке задания: pr_merge/pr_sequence — факты о PR, не вердикты (круг 4).

RECONCILE_DEFAULT_DAYS = 14   # окно свёртки без --days
GH_CALL_LIMIT = 40            # вызовов gh pr list за один запуск; сверх — причина budget
RECONCILE_GH_TIMEOUT_S = 20
# PR_SOURCE объявлен выше рядом с REVIEW_SOURCE
# ветка как аргумент gh: без управляющих символов и без ведущего «-» (чтобы не стать флагом)
BRANCH_RE = re.compile(r"[^\x00-\x1f\x7f-][^\x00-\x1f\x7f]{0,255}")
# порядок причин в сводке; вердикты — первыми
MAIN_BRANCH = "main"          # приёмка — PR, слитый в main; иная база — не проверяем, ставим not_main
RECONCILE_REASONS = ("accept", "return", "pending", "closed_unmerged", "not_main", "no_pr", "not_in_pr",
                     "superseded", "no_commit", "gh_error", "budget", "budget_time", "no_repo", "no_key",
                     "incomplete_group")


def workdir_origin(workdir) -> tuple[str | None, str]:
    """(url remote origin, источник) рабочей копии задания — тем же чтением текста .git,
    что repo_name (git не запускается, S7). Источник: 'workdir' — копия на месте; 'ancestor' —
    копия удалена (ветку слили, worktree сняли), URL взят у ближайшего существующего каталога
    выше с .git и потому требует подтверждения именем репо из записи run (см.
    reconcile_verdicts); 'none' — не определён (нет .git, нет origin, путь не абсолютный).
    URL наружу не печатается — только короткое имя."""
    text = str(workdir) if workdir else ""
    if not text.strip() or not os.path.isabs(text):
        return None, "none"
    path = Path(text)
    git_dir = _shared_git_dir(path)
    url = _origin_url(git_dir / "config") if git_dir else None
    if not url:
        return None, "none"
    return url, ("workdir" if path.is_dir() else "ancestor")


def default_pr_runner(repo: str, branch: str, *, timeout: float = RECONCILE_GH_TIMEOUT_S) -> list[dict]:
    """ОДИН вызов `gh pr list --repo R --head BRANCH --state all --json number,state,createdAt,
    mergedAt,commits,baseRefName` на группу (репозиторий, ветка), без перебора страниц. Ненулевой код
    gh, таймаут или не-список в ответе — исключение: вызывающий ставит причину gh_error; сам
    вывод gh (может нести частное) наружу не передаётся."""
    proc = subprocess.run(
        ["gh", "pr", "list", "--repo", repo, "--head", branch, "--state", "all",
         "--json", "number,state,createdAt,mergedAt,commits,baseRefName"],
        capture_output=True, text=True, timeout=min(timeout, RECONCILE_GH_TIMEOUT_S), check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"gh exit {proc.returncode}")
    data = json.loads(proc.stdout)
    if not isinstance(data, list):
        raise ValueError("gh вернул не список")
    return data


def shared_gh_budget():
    """Общий почасовой бюджет запросов GitHub хоста — tools/hw_ci.py (GhBudget: файл
    HW_GH_BUDGET_STATE, доля HW_CI_GH_BUDGET), тот же счётчик, что у ожидателей CI: каждый
    вызов gh свёртки берёт единицу, без ожидания (take(None) — разовый отказ, не сон).
    Модуль вне чекаута или не импортируется — None: необязательный помощник не блокирует
    свёртку, остаётся лимит вызовов на запуск, в сводке пометка unavailable."""
    folder = str(Path(__file__).resolve().parents[1])
    if folder not in sys.path:
        sys.path.append(folder)  # append, не insert: тёзки из tools/ не перекрывают модули hw-run
    try:
        import hw_ci  # лениво: нужен только сверке с gh

        class ReconcileBudget(hw_ci.GhBudget):
            def take(self, max_wait):
                return super().take(max_wait, nonblocking_lock=True)

        return ReconcileBudget(hw_ci.gh_budget_path(), hw_ci.gh_budget_share(), time.time, time.sleep)
    except Exception:  # noqa: BLE001 — необязательный помощник: отказ не меняет решение
        return None


def _pr_number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _is_merged(pr, base: str | None) -> bool:
    """PR слит; base задан — только в эту ветку, None — в любую (для not_main)."""
    return (isinstance(pr, dict) and pr.get("state") == "MERGED"
            and (base is None or pr.get("baseRefName") == base))


def _histories(prs: list[dict]) -> list[list[str]]:
    """Списки oid коммитов каждого PR — в порядке истории, каким его показывает PR."""
    return [[commit["oid"] for commit in (pr.get("commits") or [])
             if isinstance(commit, dict) and isinstance(commit.get("oid"), str)]
            for pr in prs if isinstance(pr, dict)]


def _started_before(earlier: dict, later: dict, histories: list[list[str]]) -> bool:
    """True, когда в истории одного PR старт later стоит раньше конца earlier: later начался
    НЕ после earlier. Общих коммитов в одном списке нет — lineage неизвестна, считается
    «после» (время старта уже проверено вызывающим)."""
    for oids in histories:
        if earlier["head_end"] in oids and later["head_start"] in oids:
            return oids.index(later["head_start"]) < oids.index(earlier["head_end"])
    return False


def plan_group(jobs: list[dict], prs: list[dict]) -> list[dict]:
    """Решение по заданиям одной группы (репозиторий, ветка) — чистая функция. Все задания
    здесь с коммитом (head_end != head_start; некоммитившие разбирает вызывающий).

    - PR слит: accept — последнему по времени заданию задачи, чей head_end среди коммитов PR;
      более раннему кругу той же задачи и того же PR, после которого был ещё круг
      (его head_start — в истории PR не раньше head_end этого), — return;
    - коммит в PR, но принято последнее задание, а «более позднего круга после этого» нет
      (параллельный круг) — без записи, superseded;
    - коммита нет среди коммитов слитого PR и более позднего круга нет — not_in_pr;
    - PR нет — no_pr, открыт — pending, закрыт без слияния — closed_unmerged;
    - слит в другую ветку, не в main — not_main: приёмкой не считается и не проверяется.

    Возвращает по заданию {job_id, verdict, reason, pr, base} — verdict и reason
    взаимоисключающи; base — база PR, по которому решено (без PR — None)."""
    ordered = sorted(jobs, key=lambda job: (job["ts"], job["job_id"]))
    merged = [pr for pr in prs if _is_merged(pr, MAIN_BRANCH)]
    if not merged:
        elsewhere = [pr for pr in prs if _is_merged(pr, None)]
        if elsewhere:  # слит, но не в main: каким PR — видно, вердикта нет
            first = min(elsewhere, key=lambda pr: (_pr_number(pr.get("number")) or 0))
            return [{"job_id": job["job_id"], "verdict": None, "reason": "not_main",
                     "pr": _pr_number(first.get("number")), "base": first.get("baseRefName")}
                    for job in ordered]
        wanted = "OPEN" if any(isinstance(pr, dict) and pr.get("state") == "OPEN" for pr in prs) \
            else "CLOSED"
        reason = {"OPEN": "pending", "CLOSED": "closed_unmerged"}[wanted] if prs else "no_pr"
        number = _pr_number(next((pr.get("number") for pr in prs if isinstance(pr, dict)
                                  and pr.get("state") == wanted), None))
        return [{"job_id": job["job_id"], "verdict": None, "reason": reason, "pr": number, "base": None}
                for job in ordered]
    histories = _histories(merged)

    def in_window(job: dict, pr: dict) -> bool:
        try:
            created = datetime.datetime.fromisoformat(pr["createdAt"].replace("Z", "+00:00"))
            merged_at = datetime.datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00"))
            return (created.tzinfo is not None and merged_at.tzinfo is not None
                    and created.timestamp() <= job["ts"] <= merged_at.timestamp())
        except (KeyError, TypeError, ValueError, OverflowError, OSError, AttributeError):
            return False

    assigned = []
    for job in ordered:
        exact = [i for i, oids in enumerate(histories) if job["head_end"] in oids]
        matches = exact if exact else [i for i, pr in enumerate(merged) if in_window(job, pr)]
        assigned.append(matches[0] if len(matches) == 1 else None)

    rows = []
    for index, job in enumerate(ordered):
        pr_index = assigned[index]
        task_id = job.get("task_id")
        peers = [i for i, other in enumerate(ordered) if assigned[i] == pr_index and pr_index is not None
                 and (i == index or task_id and other.get("task_id") == task_id)]
        in_pr = [i for i in peers if ordered[i]["head_end"] in histories[pr_index]] if pr_index is not None else []
        later = any(i > index and not _started_before(job, ordered[i], [histories[pr_index]]) for i in peers)
        verdict = reason = None
        if in_pr and index == in_pr[-1]:
            verdict = "accept"
        elif later:
            verdict = "return"
        else:
            reason = "superseded" if index in in_pr else "not_in_pr"
        number = _pr_number(merged[pr_index].get("number")) if pr_index is not None else None
        rows.append({"job_id": job["job_id"], "verdict": verdict, "reason": reason, "pr": number,
                     "base": MAIN_BRANCH})
    return rows


def _safe_chain(value) -> str | None:
    """Цепочка группы — task_id, иначе ветка: только в форме ключа хранилища
    (SAFE_FIELD_RE допускает «/» — в отличие от SAFE_ID_RE ручного --chain); иначе None,
    и цепочкой остаётся само задание."""
    return value if isinstance(value, str) and SAFE_FIELD_RE.fullmatch(value) else None


def _ordered_reasons(reasons: Counter) -> dict:
    """Причины в порядке RECONCILE_REASONS (вердикты первыми), неизвестные — в конце."""
    known = {name: reasons[name] for name in RECONCILE_REASONS if reasons.get(name)}
    extra = sorted(name for name in reasons if name not in RECONCILE_REASONS)
    return {**known, **{name: reasons[name] for name in extra}}


def _reconcile_closed(job_id: str, records: list[dict]) -> bool:
    """Задание уже получило вердикт свёртки/ревью/ручной score — повторную запись не планируем.
    Битый файл решения (#754): задание не переписывается и не роняет сводку целиком —
    остаётся закрытым контекстом группы."""
    try:
        if effective_verdict(job_id, records) is not None:
            return True
    except ScoresError:
        return True
    if _pr_merge_decision(job_id, records) is not None:
        return True
    return any(r.get("kind") == "verdict" and r.get("job_id") == job_id
               and r.get("source") == "pr_sequence" for r in records)


def _group_incomplete(members: list[dict], records: list[dict], jobs_root: Path) -> bool:
    """Группа неполна: в журнале есть задание той же задачи, папку которого снял prune."""
    import hw_run  # лениво: проверка id задания

    task_ids = {job.get("task_id") for job in members if isinstance(job.get("task_id"), str)}
    if not task_ids:
        return False
    member_ids = {job["job_id"] for job in members}
    for record in records:
        if record.get("kind") != "run":
            continue
        job_id = record.get("job_id")
        if not isinstance(job_id, str) or job_id in member_ids or record.get("task_id") not in task_ids:
            continue
        if not hw_run.SAFE_ID_RE.fullmatch(job_id):
            continue
        if (jobs_root / job_id).is_dir():
            continue
        return True
    return False


def _reconcile_candidates(jobs: list[dict], records: list[dict]) -> tuple[list[dict], dict, dict, list[dict]]:
    """(кандидаты, счётчики пропуска, имя репо последней записи run по заданию, оценённые
    задания — контекст плана групп без записи). Кандидат —
    mode=implementation с непустыми branch и head_end, ветка годится аргументом gh, и у задания
    нет записи kind=verdict: ручной вердикт закрывает вопрос так же, как сверка."""
    run_repo: dict[str, str] = {}
    for record in records:
        job_id = record.get("job_id")
        if not isinstance(job_id, str):
            continue
        if record.get("kind") == "run" and isinstance(record.get("repo"), str):
            run_repo[job_id] = record["repo"]
    skipped: Counter = Counter()
    candidates, context = [], []
    for job in jobs:
        if job["mode"] != "implementation":
            skipped["not_implementation"] += 1
        elif not job["branch"]:
            skipped["no_branch"] += 1
        elif not job["head_end"]:
            skipped["no_head_end"] += 1
        elif not BRANCH_RE.fullmatch(job["branch"]):
            skipped["bad_branch"] += 1
        elif _reconcile_closed(job["job_id"], records):
            skipped["has_verdict"] += 1
            # Уже оценённое задание не пишется заново, но остаётся контекстом плана группы:
            # иначе прежний superseded-круг станет «последним» и получит второй accept.
            context.append(job)
        else:
            candidates.append(job)
    names = ("not_implementation", "no_branch", "no_head_end", "bad_branch", "has_verdict")
    return candidates, {name: skipped[name] for name in names}, run_repo, context


def _place_candidate(job: dict, origin_of, run_repo: dict) -> tuple[dict, tuple | None]:
    """(строка сводки, группа (origin, ветка) | None). Вне групп остаются no_commit (агент не
    коммитил) и no_repo: копия на месте даёт репозиторий, удалённая — только через
    существующего предка с .git, подтверждённого именем репо из записи run."""
    url, origin = origin_of(job["workdir"])
    short = safe_repo_name(repo_name_from_url(url)) if url else None
    row = {"job_id": job["job_id"], "verdict": None, "reason": None, "pr": None, "base": None,
           "repo": short, "branch": job["branch"], "repo_source": origin}
    if job["head_end"] == job["head_start"]:
        row["reason"] = "no_commit"
        return row, None
    if origin == "workdir" or (origin == "ancestor" and short and run_repo.get(job["job_id"]) == short):
        return row, (url, job["branch"])
    row["reason"] = "no_repo"
    return row, None


def _fetch_outcomes(newest_first: list, gh_runner, budget, gh_limit: int, deadline: float | None,
                    apply_outcome) -> tuple[int, str]:
    """Обработать группы по очереди; вернуть число вызовов gh и состояние общего бюджета.
    Исход группы — список PR или причина budget, budget_time либо gh_error."""
    calls, shared = 0, "ok" if budget is not None else "unavailable"
    for key, members in newest_first:
        if deadline is not None and time.monotonic() >= deadline:
            outcome = "budget_time"
        elif calls >= gh_limit:
            outcome = "budget"
        elif budget is not None and not budget.take(None):
            outcome, shared = "budget", "exhausted"
        else:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                outcome = "budget_time"
            else:
                calls += 1
                try:
                    if gh_runner is default_pr_runner and remaining is not None:
                        outcome = gh_runner(*key, timeout=remaining)
                    else:
                        outcome = gh_runner(*key)
                except Exception:  # noqa: BLE001 — вывод gh не передаётся
                    outcome = "gh_error"
                if deadline is not None and time.monotonic() >= deadline:
                    outcome = "budget_time"
        apply_outcome(key, members, outcome)
    return calls, shared


def _apply_plans(newest_first: list, outcomes: dict, by_id: dict, reasons: Counter,
                 context: dict | None = None) -> dict:
    """Решения групп — в строки сводки; цепочка задания — его task_id или ветка. context —
    уже оценённые задания тех же групп: участвуют в плане, но строк и записей не получают."""
    chains = {}
    for key, members in newest_first:
        outcome = outcomes[key]
        if isinstance(outcome, str):
            for job in members:
                by_id[job["job_id"]]["reason"] = outcome
            reasons[outcome] += len(members)
            continue
        decisions = plan_group(list(members) + list((context or {}).get(key, ())), outcome)
        for job in members:
            chains[job["job_id"]] = _safe_chain(job.get("task_id") or job["branch"])
        for decision in decisions:
            if decision["job_id"] not in by_id:
                continue  # контекст: решение по нему уже записано раньше
            by_id[decision["job_id"]].update(verdict=decision["verdict"], reason=decision["reason"],
                                             pr=decision["pr"], base=decision["base"])
            if decision["reason"]:
                reasons[decision["reason"]] += 1
    return chains


def _has_verdict(job_id: str):
    """Предикат «у задания уже есть вердикт (любого источника)» по текущему содержимому
    хранилища — для проверки под блокировкой в момент записи (append_record, skip_if)."""
    return lambda records: any(r.get("kind") == "verdict" and r.get("job_id") == job_id for r in records)




def _write_planned(rows: list[dict], chains: dict, reasons: Counter, dry_run: bool,
                   deadline: float | None = None, skipped: dict | None = None) -> tuple[Counter, int]:
    """(записано по вердиктам, подтверждено обратным чтением). Ключ — verdict_key: отказ score
    (связки нет в текущем roster и прочие) — причина no_key, записи нет; сама запись — тем же
    путём, что ручной score, с source pr_merge и без файла в папке задания. «У задания уже есть
    вердикт» проверяется ещё раз ПОД блокировкой хранилища (skip_if, по хвосту чтения stats):
    между чтением записей свёрткой и записью мог записаться параллельный review или ручной
    score — второй вердикт не пишется, задание уходит в skipped.has_verdict (#663, находка 2).
    dry_run ничего не пишет; сбой записи — ScoresError, как у score."""
    import hw_run  # лениво: корень заданий — hw-run

    root = hw_run.jobs_root()
    written: Counter = Counter()
    for row in rows:
        if row["verdict"] is None:
            continue
        try:
            key = verdict_key(root / row["job_id"])
        except ScoresError:
            row["verdict"], row["reason"] = None, "no_key"
            reasons["no_key"] += 1
            continue
        if not dry_run:
            lock_wait = LOCK_WAIT_S
            if deadline is not None:
                lock_wait = min(LOCK_WAIT_S, deadline - time.monotonic())
                if lock_wait <= 0:
                    # Время reconcile вышло: не пишем, следующий запуск подберёт задание заново.
                    row["verdict"], row["reason"] = None, "budget_time"
                    reasons["budget_time"] += 1
                    continue
            source = PR_SOURCE if row["verdict"] == "accept" else "pr_sequence"
            outcome = claim_verdict(key, row["verdict"], chain=chains.get(row["job_id"]), source=source,
                                    lock_wait_s=lock_wait)
            if outcome["record"] is None:
                row["verdict"], row["reason"] = None, "has_verdict"
                if skipped is not None:
                    skipped["has_verdict"] += 1
                continue
            written[row["verdict"]] += 1
        reasons[row["verdict"]] += 1
    confirmed = 0
    if written:
        wanted = {row["job_id"] for row in rows if row["verdict"] is not None}
        confirmed = sum(1 for record in read_records() if record.get("kind") == "verdict"
                        and record.get("source") in (PR_SOURCE, "pr_sequence") and record.get("job_id") in wanted)
    return written, confirmed


def reconcile_verdicts(jobs: list[dict], records: list[dict], *, gh_runner, origin_of=workdir_origin,
                       budget=None, gh_limit: int = GH_CALL_LIMIT, dry_run: bool = False,
                       time_budget_s: float | None = None) -> dict:
    """Свёртка заданий окна с PR их веток (аудит П6). jobs — result.json заданий окна
    (collect_job_results), records — текущее хранилище. Группа — (origin рабочей копии, ветка),
    одна на вызов gh_runner; группы идут от самых свежих. Решение — plan_group. dry_run решает
    всё, включая no_key, но не пишет. Повторный запуск идемпотентен: у записанных уже есть
    вердикт — по records, а при параллельной записи между чтением и записью — по проверке под
    блокировкой хранилища (skipped.has_verdict). Возвращает сводку: счётчики причин, written,
    confirmed и по заданию {job_id, verdict|reason, pr, base, repo (короткое имя), branch,
    repo_source} — без URL, путей и текстов заданий."""
    if isinstance(gh_limit, bool) or not isinstance(gh_limit, int) or gh_limit < 1:
        raise ScoresError("лимит вызовов gh должен быть целым числом не меньше 1")
    deadline = None if time_budget_s is None else time.monotonic() + max(0, time_budget_s)
    candidates, skipped, run_repo, judged_jobs = _reconcile_candidates(jobs, records)
    reasons: Counter = Counter()
    rows, groups = [], {}
    for job in candidates:
        row, group = _place_candidate(job, origin_of, run_repo)
        rows.append(row)
        if row["reason"]:
            reasons[row["reason"]] += 1
        if group is not None:
            groups.setdefault(group, []).append(job)
    context: dict = {}
    for job in judged_jobs:
        _row, group = _place_candidate(job, origin_of, run_repo)
        if group in groups:  # только группы, которые и так идут в gh: контекст не тратит вызовов
            context.setdefault(group, []).append(job)
    import hw_run  # лениво: корень заданий — неполная группа после prune

    jobs_root = hw_run.jobs_root()
    newest_first = sorted(groups.items(), key=lambda item: (-max(j["ts"] for j in item[1]), item[0]))
    by_id = {row["job_id"]: row for row in rows}
    written: Counter = Counter()
    confirmed = 0
    complete: list = []
    for key, members in newest_first:
        if _group_incomplete(members, records, jobs_root):
            for job in members:
                by_id[job["job_id"]]["reason"] = "incomplete_group"
            reasons["incomplete_group"] += len(members)
        else:
            complete.append((key, members))
    newest_first = complete

    def apply_outcome(key, members, outcome):
        nonlocal confirmed
        chains = _apply_plans([(key, members)], {key: outcome}, by_id, reasons, context)
        group_written, group_confirmed = _write_planned([by_id[job["job_id"]] for job in members],
                                                        chains, reasons, dry_run, deadline, skipped)
        written.update(group_written)
        confirmed += group_confirmed

    calls, shared = _fetch_outcomes(newest_first, gh_runner, budget, gh_limit, deadline, apply_outcome)
    return {
        "dry_run": dry_run,
        "candidates": len(candidates),
        "skipped": skipped,
        "groups": len(groups),
        "gh_calls": calls,
        "gh_limit": gh_limit,
        "shared_budget": shared,
        "reasons": _ordered_reasons(reasons),
        "written": _ordered_reasons(written),
        "confirmed": confirmed,
        "jobs": rows,
    }


def render_reconcile(summary: dict) -> str:
    """Текст сводки свёртки: счётчики причин и по заданию вердикт/причина с коротким именем
    репозитория и веткой. Без URL, путей, номеров заданий вне id и текстов заданий."""
    mode = "dry-run, ничего не записано" if summary["dry_run"] else "запись в хранилище"
    lines = [f"hw-run score --reconcile: окно {summary['days']} дн., {mode}."]
    lines.append(f"кандидатов {summary['candidates']}, групп {summary['groups']}, "
                 f"вызовов gh {summary['gh_calls']} из {summary['gh_limit']}; "
                 f"общий бюджет gh: {summary['shared_budget']}.")
    skipped = ", ".join(f"{name} {count}" for name, count in summary["skipped"].items() if count) or "ничего"
    lines.append(f"пропущено: {skipped}.")
    decisions = ", ".join(f"{name} {count}" for name, count in summary["reasons"].items()) or "нет"
    lines.append(f"решения: {decisions}.")
    if not summary["dry_run"]:
        written = ", ".join(f"{name} {count}" for name, count in summary["written"].items()) or "ничего"
        lines.append(f"записано: {written}; подтверждено обратным чтением: {summary['confirmed']}.")
    for row in summary["jobs"]:
        pr = f"  PR #{row['pr']}" if row.get("pr") is not None else ""
        lines.append(f"  {row['job_id']}  {_visible(row['verdict'] or row['reason']):<16}"
                     f"{_visible(row['repo'] or '-')}/{_visible(row['branch'])}{pr}")
    lines.append("accept здесь — «слито после CI и Codex», не merge-gate и не замена ревью; "
                 "status=ok задания приёмкой не считается.")
    return "\n".join(lines)


def _positive(value, flag: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ScoresError(f"{flag} должен быть целым числом не меньше 1")
    return value


def cmd_reconcile(days: int | None = RECONCILE_DEFAULT_DAYS, dry_run: bool = False,
                  gh_limit: int | None = GH_CALL_LIMIT, as_json: bool = False,
                  now: float | None = None, time_budget_s: float | None = None) -> dict | None:
    """hw-run score --reconcile [--days N] [--dry-run] [--gh-limit N] [--json]: сверить задания
    окна (по умолчанию 14 дней) с PR их веток и записать вердикты (без --dry-run) с source
    pr_merge. Текст — в stdout; --json — словарь наверх. Живые журналы заданий только читаются;
    gh — не больше gh_limit (по умолчанию 40) вызовов чтения в пределах общего бюджета хоста.
    Решение по заданию — файл решения в каталоге хранилища и запись журнала (claim_verdict)."""
    days = _positive(RECONCILE_DEFAULT_DAYS if days is None else days, "--days")
    gh_limit = _positive(GH_CALL_LIMIT if gh_limit is None else gh_limit, "--gh-limit")
    started = time.monotonic()
    deadline = None if time_budget_s is None else started + max(0, time_budget_s)
    jobs = collect_job_results(days=days, now=now)
    records = read_records()
    import hw_run  # лениво: корень заданий — hw-run

    remaining = None if deadline is None else max(0, deadline - time.monotonic())
    summary = {"days": days, **reconcile_verdicts(
        jobs, records, gh_runner=default_pr_runner, origin_of=workdir_origin,
        budget=shared_gh_budget(), gh_limit=gh_limit, dry_run=dry_run, time_budget_s=remaining)}
    if as_json:
        return summary
    print(render_reconcile(summary))
    return None


# --- советы (#672) ------------------------------------------------------------------------------
#
# Совет — совещание нескольких разных моделей по одной дорогой или трудно обратимой развилке
# (GLOSSARY «Совет»). Записи kind: council и council_revoked живут в том же scores.jsonl и
# пишутся тем же механизмом, что вердикты: append_record под flock; уникальность council_id —
# по всему журналу (whole=True, Q32), поля — по белому списку; тексты вопроса и итога в
# хранилище не попадают — только sha256 вопроса и строка решения до 120 знаков. Качество
# совета нигде не записывается — считается при чтении stats по связанной работе (Q26/Q33).

COUNCIL_INPUT_LIMIT_BYTES = 16 * 1024   # вход `council record` — один JSON-объект не больше
COUNCIL_FIELDS = ("council_id", "task_ids", "question_sha256", "decision", "chairman",
                  "chairman_elapsed_s", "chairman_tokens", "chairman_tokens_source",
                  "elapsed_s", "repo", "members")
COUNCIL_MEMBER_FIELDS = ("agent", "model", "effort", "elapsed_s", "tokens", "tokens_source",
                         "grade", "job_id")


def _council_id(value, path: str = "council_id") -> str:
    import hw_run  # лениво: регэксп id — hw_run

    if not isinstance(value, str) or not hw_run.SAFE_ID_RE.fullmatch(value):
        raise ScoresError(f"{path}: нужен id формы {hw_run.SAFE_ID_RE.pattern}")
    return value


def _council_text(value, path: str, limit: int) -> str:
    """Текстовое поле совета: строка без управляющих символов, не длиннее limit; иначе отказ
    с путём поля и правилом — значение не повторяется."""
    if not _text_ok(value, limit):
        raise ScoresError(f"{path}: нужна строка до {limit} знаков без управляющих символов")
    return value


def _council_number(value, path: str, low: float, high: float):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ScoresError(f"{path}: нужно число от {low:g} до {high:g} или null")
    return value


def _council_tokens_source(value, path: str):
    if value is None or value in ("reported", "estimated"):
        return value
    raise ScoresError(f"{path}.tokens_source: нужно reported, estimated или null")


def _council_roster() -> dict:
    """{id: запись} текущего roster: председатель и члены должны быть в нём. Для агента с
    блоком hw_run модель — ключ его hw_run.models, уровень — ключ efforts (правило verdict_key);
    для своего маршрута (launch) — только регэксп ключа (Q20)."""
    return {entry.get("id"): entry for entry in _roster_entries() if isinstance(entry, dict)}


def _council_member(raw, index: int, roster: dict, records: list[dict]) -> dict:
    """Проверенный член совета. С job_id — ровно два поля входа (job_id и grade), в хранилище
    разворачивается из последней run-записи: она обязана существовать, быть успешной, иметь
    вид council и не иметь задачи (Q19/Q34); иначе явный член по roster/регэкспу (Q20).
    Отказ называет путь поля и правило, значение не повторяется."""
    path = f"members[{index}]"
    if not isinstance(raw, dict):
        raise ScoresError(f"{path}: нужен объект члена совета")
    unknown = sorted(set(raw) - set(COUNCIL_MEMBER_FIELDS))
    if unknown:
        raise ScoresError(f"{path}.{unknown[0]}: неизвестное поле")
    if "grade" not in raw:
        raise ScoresError(f"{path}.grade: нужна слепая оценка 1–5 или null (ответа не было)")
    grade = raw["grade"]
    if grade is not None and (isinstance(grade, bool) or not isinstance(grade, int) or not 1 <= grade <= 5):
        raise ScoresError(f"{path}.grade: нужно целое 1–5")
    if "job_id" in raw:
        extra = [field for field in ("agent", "model", "effort", "elapsed_s", "tokens", "tokens_source")
                 if field in raw]
        if extra:
            raise ScoresError(f"{path}.{extra[0]}: рядом с job_id бывает только grade")
        job_id = _council_id(raw["job_id"], f"{path}.job_id")
        runs = [r for r in records if r.get("kind") == "run" and r.get("job_id") == job_id]
        if not runs:
            raise ScoresError(f"{path}.job_id: у запуска нет записи — ответ не разворачивается")
        run = runs[-1]  # как у вердикта: последняя запись задания
        if run.get("status") != "ok" or run.get("effort_match") is False:
            raise ScoresError(f"{path}.job_id: запуск не успешен — ответом совета не считается")
        if run.get("work_kind") != "council":
            raise ScoresError(f"{path}.job_id: запуск не вида council")
        if run.get("task_id") is not None:
            raise ScoresError(f"{path}.job_id: у запуска есть задача")
        member = {"agent": run.get("agent"), "model": run.get("model"), "effort": run.get("effort"),
                  "elapsed_s": run.get("elapsed_s"), "tokens": run.get("tokens"),
                  "tokens_source": run.get("tokens_source"), "grade": grade, "job_id": job_id}
    else:
        agent = _council_id(raw.get("agent"), f"{path}.agent")
        entry = roster.get(agent)
        if entry is None:
            raise ScoresError(f"{path}.agent: агента нет в текущем roster")
        model = raw.get("model")
        block = entry.get("hw_run") if isinstance(entry.get("hw_run"), dict) else {}
        models = block.get("models") if isinstance(block.get("models"), dict) else None
        effort = raw.get("effort")
        if models is not None:  # hw-run агент: ключ моделей и уровень — по roster
            if not isinstance(model, str) or model not in models:
                raise ScoresError(f"{path}.model: у агента такой модели нет в roster hw_run")
            efforts = (models.get(model) or {}).get("efforts") or {}
            if effort is not None and (not isinstance(effort, str) or effort not in efforts):
                raise ScoresError(f"{path}.effort: у модели такого уровня нет в roster hw_run")
        else:  # свой маршрут (launch): только регэксп ключа
            if not isinstance(model, str) or not SAFE_FIELD_RE.fullmatch(model):
                raise ScoresError(f"{path}.model: нужен ключ модели формы {SAFE_FIELD_RE.pattern}")
            if effort is not None and (not isinstance(effort, str) or not SAFE_FIELD_RE.fullmatch(effort)):
                raise ScoresError(f"{path}.effort: нужен ключ уровня формы {SAFE_FIELD_RE.pattern}")
        member = {"agent": agent, "model": model, "effort": effort,
                  "elapsed_s": _council_number(raw.get("elapsed_s"), f"{path}.elapsed_s",
                                               *NUMBER_LIMITS["elapsed_s"]),
                  "tokens": _council_number(raw.get("tokens"), f"{path}.tokens", 0, MAX_TOKENS),
                  "tokens_source": _council_tokens_source(raw.get("tokens_source"), path),
                  "grade": grade}
    if member["grade"] is None and (member["tokens"] is not None or member["elapsed_s"] is not None):
        raise ScoresError(f"{path}.grade: ответа не было — null вместе с токенами и временем")
    return member


def _council_body(document: dict, roster: dict, records: list[dict]) -> dict:
    """Проверенный документ совета без ts/kind: белый список полей, члены по тем же правилам;
    вопрос — только его sha256, тексты в хранилище не попадают."""
    unknown = sorted(set(document) - set(COUNCIL_FIELDS))
    if unknown:
        raise ScoresError(f"{unknown[0]}: неизвестное поле")
    body = {"council_id": _council_id(document.get("council_id"))}
    tasks = document.get("task_ids")
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 8:
        raise ScoresError("task_ids: нужен список 1–8 задач")
    import hw_run  # лениво: регэксп задачи — hw_run

    cleaned = []
    for task in tasks:
        if not isinstance(task, str) or not hw_run.TASK_ID_RE.fullmatch(task):
            raise ScoresError(f"task_ids: задача не формы {hw_run.TASK_ID_RE.pattern}")
        if task in cleaned:
            raise ScoresError("task_ids: задачи повторяются")
        cleaned.append(task)
    body["task_ids"] = cleaned
    sha = document.get("question_sha256")
    if not isinstance(sha, str) or not QUESTION_SHA_RE.fullmatch(sha):
        raise ScoresError("question_sha256: нужна 64-значная hex-строка SHA-256 текста вопроса")
    body["question_sha256"] = sha
    body["decision"] = _council_text(document.get("decision"), "decision", DECISION_LIMIT)
    chairman = _council_id(document.get("chairman"), "chairman")
    if chairman not in roster:
        raise ScoresError("chairman: агента нет в текущем roster")
    body["chairman"] = chairman
    members_raw = document.get("members")
    if not isinstance(members_raw, list) or not 2 <= len(members_raw) <= 8:
        raise ScoresError("members: нужен список 2–8 членов")
    body["members"] = [_council_member(raw, index, roster, records)
                       for index, raw in enumerate(members_raw)]
    if chairman in {member["agent"] for member in body["members"]}:
        raise ScoresError("chairman: председатель не входит в состав — он не отвечает в совете")
    pairs = [(member["agent"], member["model"]) for member in body["members"]]
    if len(set(pairs)) != len(pairs):
        raise ScoresError("members: пара агент+модель повторяется")
    if document.get("repo") is not None:
        body["repo"] = _council_text(document["repo"], "repo", 256)
    body["elapsed_s"] = _council_number(document.get("elapsed_s"), "elapsed_s", *NUMBER_LIMITS["elapsed_s"])
    body["chairman_elapsed_s"] = _council_number(document.get("chairman_elapsed_s"),
                                                 "chairman_elapsed_s", *NUMBER_LIMITS["elapsed_s"])
    body["chairman_tokens"] = _council_number(document.get("chairman_tokens"), "chairman_tokens",
                                              0, MAX_TOKENS)
    body["chairman_tokens_source"] = _council_tokens_source(document.get("chairman_tokens_source"), "chairman")
    return body


def _append_council(record: dict, claimed) -> bool:
    """Запись совета под flock с полной проверкой предиката по всему журналу; OSError —
    ScoresError, чтобы CLI ответил отказом с кодом 2."""
    try:
        return append_record(record, whole=True, skip_if=claimed)
    except ScoresError:
        raise
    except OSError as exc:
        raise ScoresError("хранилище оценок не принимает запись") from exc


def record_council(document: dict, *, now: float | None = None) -> dict:
    """hw-run council record: записать совет — kind: council, ts ставит команда (момент записи
    сразу после итога: от него отсчитываются срок и окно). Отказ — ScoresError, ничего не
    записано; дубль council_id — отказ «уже есть». Возвращает записанную запись (печатает CLI)."""
    records = read_records()
    body = _council_body(document, _council_roster(), records)
    record = {"ts": time.time() if now is None else float(now), "kind": "council", **body}
    if len((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")) > LINE_LIMIT_BYTES:
        raise ScoresError("запись совета длиннее 4 КБ — сократите состав или поля")
    cid = record["council_id"]
    if not _append_council(record, lambda rows: any(
            r.get("kind") in COUNCIL_KINDS and r.get("council_id") == cid for r in rows)):
        raise ScoresError("council_id уже есть в хранилище — второй записи не будет")
    return record


def revoke_council(council_id: str, reason: str, *, now: float | None = None) -> dict:
    """hw-run council revoke: отменить решение совета — запись kind: council_revoked с причиной;
    repo копируется из записи совета, иначе отмена невидима под stats --repo (Q36). Неизвестный
    id, повтор отмены и пустая причина — отказ; обе проверки «уже есть» — под той же блокировкой,
    что и запись. Возврата отмены нет."""
    cid = _council_id(council_id)
    _council_text(reason, "--reason", 256)
    if not reason.strip():
        raise ScoresError("--reason: нужна непустая причина отмены")
    councils = [r for r in read_records()
                if r.get("kind") == "council" and r.get("council_id") == cid]
    if not councils:
        raise ScoresError("совета с таким council_id нет в хранилище — отменять нечего")
    record = {"ts": time.time() if now is None else float(now), "kind": "council_revoked",
              "council_id": cid, "reason": reason}
    if isinstance(councils[-1].get("repo"), str):  # строка сериализуется до блокировки: repo сейчас
        record["repo"] = councils[-1]["repo"]

    def claimed(rows: list[dict]) -> bool:
        if any(r.get("kind") == "council_revoked" and r.get("council_id") == cid for r in rows):
            raise ScoresError("решение совета уже отменено — второй отмены не будет")
        if not any(r.get("kind") == "council" and r.get("council_id") == cid for r in rows):
            raise ScoresError("совета с таким council_id нет в хранилище — отменять нечего")
        return False

    _append_council(record, claimed)
    return record


def cmd_council_record(raw: bytes) -> dict:
    """hw-run council record FILE ('-' — stdin; байты читает hw_run): один JSON-объект ≤16 КБ,
    UTF-8. Успех — записанная запись; отказ — ScoresError (код 2), ничего не записано."""
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ScoresError("вход совета — не UTF-8") from exc
    try:
        document = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ScoresError("вход совета — не один JSON-объект") from exc
    if not isinstance(document, dict):
        raise ScoresError("вход совета — не JSON-объект")
    return record_council(document)


def cmd_council_revoke(council_id: str, reason: str) -> dict:
    """hw-run council revoke ID --reason R: вернуть записанную запись отмены."""
    return revoke_council(council_id, reason)


# --- подсказка -----------------------------------------------------------------------------------


def _warn(message: str) -> None:
    print(f"hw-run warning: {message}", file=sys.stderr)


def _effort_order() -> tuple:
    import hw_run  # лениво: один источник уровней — hw_run.EFFORT_LEVELS

    return hw_run.EFFORT_LEVELS


def _default_effort(efforts: dict, task_mode: str | None = None) -> tuple[str | None, str | None]:
    import hw_run  # лениво: одна функция уровня по умолчанию — hw_run.default_effort_level (#664)

    return hw_run.default_effort_level(efforts, task_mode=task_mode)


def _with_effort_reason(entries: list[dict], chosen: tuple[str, str, str | None], reason: str
                        ) -> tuple[tuple[str, str, str | None], str]:
    """Модель, у которой без явного max/ultra уровня нет, не печатается как «уровень=max»."""
    agent, model, effort = chosen
    if effort is not None:
        return chosen, reason
    for entry in entries:
        if entry.get("id") != agent:
            continue
        spec = ((entry.get("hw_run") or {}).get("models") or {}).get(model) or {}
        efforts = spec.get("efforts") or {}
        if efforts and set(efforts) <= {"max", "ultra"}:
            return chosen, f"{reason}; только явно"
        break
    return chosen, reason


_UNSET = object()


def model_name(model_id) -> str:
    """Имя модели без префикса провайдера: glm-5.4 у pi и zai-coding-plan/glm-5.4 у opencode2 —
    одна модель (решение владельца 30.11: ограничения у модели, не у программы)."""
    return str(model_id).rpartition("/")[2]


def _model_records(model_id) -> list[dict]:
    """Записи roster с ролью (can — список), чей рецепт даёт модель по имени без префикса
    провайдера: тот же разворот рецептов, каким реестр разрешает запуск (model_roles читает роли
    здесь, у запускаемой модели)."""
    import hw_run

    registry = hw_run.model_registry()
    name = model_name(model_id)
    return [entry for entry in _roster().get("models") or []
            if isinstance(entry.get("hw_run"), dict) and isinstance(entry.get("can"), list)
            and any(model_name(mid) == name
                    for key, spec in (entry["hw_run"].get("models") or {}).items()
                    for mid in registry.recipe_ids(entry["hw_run"].get("cli"), key, spec))]


def model_roles(model_id) -> frozenset[str] | None:
    """Роли запускаемой модели (решение владельца 30.11: «ограничения есть на модели — luna не
    может быть проверяющим, astra не рабочей лошадкой»): объединение can записей roster, чей рецепт
    даёт её (_model_records). Записи с ролью нет (roster не читается — тоже: подсказка с готовым
    списком записей не падает) — None: роль решает запись агента (route_allowed), явный отказ или
    допуск агентом, не молчание."""
    try:
        roles = {role for entry in _model_records(model_id) for role in entry["can"]}
    except ScoresError:
        return None
    return frozenset(roles) or None


def route_role(task_type: str, task_mode: str | None) -> str:
    """Роль маршрута (владелец 30.11: ограничения — у модели): reviewer для check/review и режима review,
    иначе worker."""
    return "reviewer" if task_type in ("check", "review") or task_mode == "review" else "worker"


def route_role_gap(entry: dict, task_type: str, task_mode: str | None, model=None, *, roles=_UNSET):
    """Недостающая роль маршрута — (роль, can решившей стороны, причина) или None, когда роль есть.
    Роль читается у запускаемой модели `model`, пока roster знает её записи (model_roles: у flash нет
    reviewer, даже если агент — glm-pi с ролью worker), иначе — у записи агента (его can); причина
    называет сторону, которая не прошла. `roles` — уже вычисленные model_roles(model): подсказка не
    разворачивает roster на каждом кандидате."""
    import hw_run

    role = route_role(task_type, task_mode)
    if (entry.get("hw_run") or {}).get("cli") in hw_run.ROLE_CHECKED_CLIS:
        # ADR 0004: a native route cannot borrow a missing roster role from another carrier.
        own_roles = entry.get("can")
        can = frozenset(own_roles) if isinstance(own_roles, list) else frozenset()
        if role not in can:
            return role, can, f"у агента {entry.get('id')} нет роли {role} (ADR 0004)"
    if roles is _UNSET:
        roles = model_roles(model) if model is not None else None
    can = frozenset((entry.get("can") or []) if roles is None else roles)
    if role in can and not (task_mode == "implementation" and "worker" not in can):
        return None
    if roles is not None:
        return role, can, f"у модели {model} в roster нет роли {role} (can: {', '.join(sorted(can)) or 'нет'})"
    return role, can, (f"у агента {entry.get('id')} нет роли {role}"
                       + (f" (записи модели {model} в roster нет — решает запись агента)" if model is not None else ""))


def route_role_refusal(entry: dict, task_type: str, task_mode: str | None, model=None, *, roles=_UNSET) -> str | None:
    """Причина недостающей роли маршрута (route_role_gap) или None."""
    gap = route_role_gap(entry, task_type, task_mode, model, roles=roles)
    return None if gap is None else gap[2]


def route_refusal(entry: dict, task_type: str, task_mode: str | None, model=None, *, roles=_UNSET) -> str | None:
    """Причина, по которой маршрут недопустим для подсказки и подмены, или None: недоступный, без
    роли (route_role_refusal), платный и быстрый маршрут. Платный маршрут допустим только с
    узким допуском (issue #1124: программа hermes, провайдер openai-api) и меткой paid_auto у самой
    записи: hermes-terra её не имеет и запускается только по имени; остальные платные закрыты.
    Программа роли не решает (opencode2 под review идёт с `--standalone` внутри песочницы —
    30.11). Подсказка и подмена — выбор, не запрет: прямой запуск (hw_run._check_route)
    жёстко требует reviewer; без worker правка идёт с предупреждением, кроме codex и
    claude (ADR 0004)."""
    if entry.get("available") is False:
        return "агент недоступен (available: false)"
    reason = route_role_refusal(entry, task_type, task_mode, model, roles=roles)
    if reason is not None:
        return reason
    block = entry.get("hw_run") or {}
    import hw_run

    if entry.get("cost") == "paid" and not hw_run.paid_auto_allowed(block):
        return "платный маршрут"
    if block.get("speed") or str(entry.get("id") or "").endswith(("-fst", "-ufst")):
        return "быстрый маршрут"
    return None


def route_allowed(entry: dict, task_type: str, task_mode: str | None, model=None, *, roles=_UNSET) -> bool:
    """SEC-03/TEST-04: единый фильтр «маршрут допустим для режима» — им отсеиваются подсказка
    (pick_agent_and_effort) и подмена (_substitute_allowed), а прямой запуск (_check_route в hw_run)
    берёт отсюда ту же роль запускаемой модели (`model`, решение владельца 30.11) или записи агента:
    без reviewer — отказ, без worker — предупреждение кроме codex и claude (ADR 0004).
    Недоступный, платный и быстрый маршрут здесь недопустимы. Живёт здесь, а не в
    hw_run: hw_scores не может импортировать hw_run на уровне модуля (цикл), hw_run уже импортирует
    hw_scores."""
    return route_refusal(entry, task_type, task_mode, model, roles=roles) is None


# --- доля воркеров claude (ADR 0004, билет 05) ------------------------------------------------------

CLAUDE_WORKER_WINDOW_DAYS = 7
CLAUDE_WORKER_MIN_RUNS = 10
CLAUDE_WORKER_MAX_SHARE = 0.10


def claude_worker_agents() -> frozenset[str]:
    """Канонические маршруты claude и их алиасы из реестрового представления ростера."""
    roster = _roster()
    aliases = roster.get("hw_run_aliases") or {}
    canonical = {entry["id"] for entry in roster.get("models") or []
                 if isinstance(entry.get("hw_run"), dict) and entry["hw_run"].get("cli") == "claude"
                 and aliases.get(entry["id"], entry["id"]) == entry["id"]}
    return frozenset(canonical | {alias for alias, target in aliases.items() if target in canonical})


def _valid_start(start) -> bool:
    if not isinstance(start, list) or len(start) != 2:
        return False
    agent, ts = start
    return (isinstance(agent, str) and SAFE_FIELD_RE.fullmatch(agent) is not None
            and isinstance(ts, (int, float)) and not isinstance(ts, bool)
            and 0 <= ts <= NUMBER_LIMITS["started_at"][1])


def claude_worker_share(records, *, now=None, window_days=CLAUDE_WORKER_WINDOW_DAYS,
                        min_runs=CLAUDE_WORKER_MIN_RUNS, max_share=CLAUDE_WORKER_MAX_SHARE) -> dict:
    """Доля воркеров claude проспективно (ADR 0004). Считаются только записи запусков implementation
    (kind: run, task_mode: implementation) в окне [now - window_days, now]; запуски review/check/advise
    (в том числе opus-claude) не входят ни в числитель, ни в знаменатель. Числитель — записи агентов
    программы claude (claude_worker_agents); агент вне roster — только в знаменателе. Планируемый
    запуск прибавляется к обоим: (claude + 1) / (total + 1). Меньше min_runs записей в окне — разрешено.
    Словарь: allowed, claude_impl, total_impl, projected («2/11»), share (доля после запуска),
    text («2/11 = 18.2%»), refusal (текст отказа или None). Читает только roster (агенты программы
    claude); записи подаёт вызывающий — хранилище и идущие задания собирает hw_run.claude_worker_records."""
    now = time.time() if now is None else now
    since = now - window_days * 86400
    claude = claude_worker_agents()
    total = claude_impl = 0
    for record in records:
        if (not isinstance(record, dict) or record.get("kind") != "run"
                or record.get("task_mode") != "implementation"):
            continue
        prior = record.get("prior_starts")
        starts = [[record.get("agent"), record.get("started_at", record.get("ts"))]]
        if isinstance(prior, list) and len(prior) <= MAX_PRIOR_STARTS:
            starts.extend(prior)
        # Пока повтор готовится, status и prior_starts могут показывать один и тот же старт.
        seen = set()
        for start in starts:
            if not _valid_start(start):
                continue
            agent, ts = start
            if not since <= ts <= now or (agent, ts) in seen:
                continue
            seen.add((agent, ts))
            total += 1
            claude_impl += agent in claude
    share = (claude_impl + 1) / (total + 1)
    projected = f"{claude_impl + 1}/{total + 1}"
    allowed = total < min_runs or share <= max_share
    refusal = None
    if not allowed:
        refusal = (f"доля воркеров claude за {window_days} дн. превышена: после запуска {projected} = "
                    f"{share * 100:.1f}% (claude {claude_impl} + 1 из {total} + 1 запусков implementation) "
                    f"> {max_share:.0%}; запуск отменён (ADR 0004)")
    return {"allowed": allowed, "claude_impl": claude_impl, "total_impl": total, "projected": projected,
            "share": round(share, 4), "text": f"{projected} = {share * 100:.1f}%", "refusal": refusal}


def check_claude_worker_share(records, *, now=None, window_days=CLAUDE_WORKER_WINDOW_DAYS,
                              min_runs=CLAUDE_WORKER_MIN_RUNS, max_share=CLAUDE_WORKER_MAX_SHARE) -> dict:
    """claude_worker_share с отказом: доля превышена — ScoresError с точными счётами и процентом
    (тот же отказ, что у roster); иначе — словарь доли."""
    share = claude_worker_share(records, now=now, window_days=window_days, min_runs=min_runs, max_share=max_share)
    if share["refusal"] is not None:
        raise ScoresError(share["refusal"])
    return share


def pick_agent_and_effort(entries: list[dict], model: str, task_type: str,
                          records: list[dict] | None = None,
                          skips: list[str] | None = None,
                          now: float | None = None,
                          auth_records: list[dict] | None = None,
                          launch_id=None) -> tuple[str | None, str | None]:
    """Агент с этой моделью в hw_run.models и наименьшим priority по роли типа (worker для
    code/large, reviewer для check/review); уровень для code/large/review — как у запуска: у agy
    default_effort ростера, для review — medium, если есть, иначе default_effort_level (#664:
    high или наибольший ниже max и ultra). Для check — наименьший не-max/ultra.
    Модель только с max/ultra без явного запроса даёт уровень None («только явно»).
    Без кандидата — (None, None).
    skips — список для причин отсечения (авто-выбор `--agent auto`, hw_run): модель без
    агента дописывает строку «модель: агент — причина» на каждый фильтр; None — не собирать.
    now — время для окна сбоя входа (auth, AUTH_EXCLUSION_S; None — текущее время).
    launch_id — см. entry_catalog_gone. Платный Hermes подбор не берёт никогда: автоматически он
    только заменяет агентов из replaces своей записи (_fallback_plan в hw_run)."""
    role = "reviewer" if task_type in ("check", "review") else "worker"
    now = time.time() if now is None else now
    order = _effort_order()
    import hw_limits
    blocks = hw_limits.active()
    import limits as live_limits
    quotas = live_limits.snapshot()
    best_rank, best_entry = None, None
    roles = model_roles(model)  # одна развёртка roster на подсказку, не на кандидата
    listed = False
    for entry in entries:
        block = entry.get("hw_run") or {}
        spec = (block.get("models") or {}).get(model)
        if spec is not None:
            listed = True
        quota_reason = hw_limits.reason(block.get("quota_pool") or model, blocks)
        if quota_reason:
            if skips is not None and spec is not None:
                skips.append(f"{model}: {entry['id']} — блок квоты: {quota_reason}")
            continue
        if spec is None:
            continue
        if block.get("cli") == "hermes":
            if skips is not None:
                skips.append(f"{model}: {entry['id']} — {PAID_REPLACEMENT_ONLY}")
            continue
        live_reason = live_limits.reason(block.get('quota'), quotas)
        if live_reason:
            print(f"skip {entry['id']}: {live_reason}", file=sys.stderr)
            if skips is not None:
                skips.append(f"{model}: {entry['id']} — {live_reason}")
            continue
        # Тот же фильтр маршрута, что у запуска/подмены (SEC-03/TEST-04): для review/check —
        # режим review, чтобы недоступные и без роли не советовались, как их не запустили бы.
        # Роль — у модели ключа (решение владельца 30.11), как у запуска --agent --model.
        route_reason = route_refusal(entry, task_type, "review" if role == "reviewer" else None,
                                      model, roles=roles)
        if route_reason:
            if skips is not None:
                skips.append(f"{model}: {entry['id']} — {route_reason}")
            continue
        if records is not None and refused_without_success(records, entry["id"], model, task_type):
            if skips is not None:
                skips.append(f"{model}: {entry['id']} — отказ confinement без первого успеха (FAIL-03)")
            continue  # FAIL-03: после отказа confinement маршрут не советуется до первого успеха
        if entry_catalog_gone(entry, model, task_type, now, launch_id):
            if skips is not None:
                skips.append(f"{model}: {entry['id']} — {CATALOG_GONE}")
            continue
        # Сбой входа (auth) без успешного запуска после него (инцидент 14.12): агент не
        # советуется, пока окно не истечёт или не случится успех; явный --agent не блокируется.
        # Единая точка для всех автоматических маршрутов — auth_excluded (алиасы ростера
        # разрешаются внутри: устаревшее имя записи или кандидата не обходит исключение).
        if auth_excluded(entry["id"], auth_records if auth_records is not None else records, now):
            if skips is not None:
                skips.append(f"{model}: {entry['id']} — сбой входа (auth) без успешного "
                             f"запуска после него; явный --agent разрешён")
            continue
        priority = (entry.get("priority") or {}).get(role)
        rank = priority if isinstance(priority, int) and not isinstance(priority, bool) else 10 ** 9
        if best_rank is None or rank < best_rank:
            best_rank, best_entry = rank, entry
    if best_entry is None:
        if skips is not None and not listed:
            skips.append(f"{model}: модели нет ни у одного агента roster")
        return None, None
    return best_entry["id"], _entry_effort(best_entry, model, task_type)


def _speed_choice(ladder: list[str], entries: list[dict], records: list[dict], task_type: str, scoring: dict,
                  now: float | None = None, auth_records: list[dict] | None = None, launch_id=None):
    """(--prefer-speed) Лучшая по баллу связка лестницы или None, если кандидатов нет.
    now — то же время, что у suggest (окно сбоя входа считается по нему, не по системным часам).
    Кандидат: связка (агент, модель, уровень, тип) с долей ПРИНЯТО (по verdict) ≥
    quality_threshold и не меньше speed_min_samples скоростных run-записей (с tokens_source);
    связка ниже порога качества не предлагается никогда. Балл = accept_share*(1-speed_weight)
    + speed_norm*speed_weight, где speed_norm — нормированная к [0,1] обратная медиана
    elapsed_s (у самой быстрой связки 1). Скорость сравнивается только внутри одного типа."""
    by_key: dict = {}
    for record in records:
        # ответы совета (#672) в скорость и качество связок не попадают
        if record.get("kind") in ("run", "verdict") and record.get("work_kind") != "council":
            by_key.setdefault(record_key(record), []).append(record)
    candidates = []
    for model in ladder:
        agent, effort = pick_agent_and_effort(entries, model, task_type, records=records, now=now,
                                             auth_records=auth_records, launch_id=launch_id)
        if agent is None:
            continue
        items = by_key.get((agent, model, effort, task_type), [])
        verdicts = _combo_quality_verdicts(items, records)
        share = (sum(1 for r in verdicts if r.get("verdict") == "accept") / len(verdicts)) if verdicts else 0.0
        if share < scoring["quality_threshold"]:
            continue
        speed_runs = [r for r in items if r.get("kind") == "run" and "tokens_source" in r]
        elapsed = [float(r["elapsed_s"]) for r in speed_runs
                   if isinstance(r.get("elapsed_s"), (int, float)) and r["elapsed_s"] > 0]
        if len(elapsed) < scoring["speed_min_samples"]:
            continue
        candidates.append({"agent": agent, "model": model, "effort": effort,
                           "share": share, "median": median(elapsed)})
    if not candidates:
        return None
    fastest = min(c["median"] for c in candidates)
    best, best_score = None, None
    for c in candidates:
        speed_norm = fastest / c["median"]
        score = c["share"] * (1 - scoring["speed_weight"]) + speed_norm * scoring["speed_weight"]
        if best_score is None or score > best_score:
            best, best_score = c, score
    reason = (f"скорость: принято {best['share']:.0%}, медиана {best['median']:.1f} с, "
              f"балл {best_score:.2f}")
    return (best["agent"], best["model"], best["effort"]), reason


# --- ревьюер по риску правки (#671, ADR 0002) -----------------------------------------------------

# Признаки риска правки под ревью (ADR 0002 ветки feat/hw-run-661-plan): с любым из них ревью
# только класс Codex. Отдельный набор от PRESET_RISKS в hw_run (гейты канона пресетов не меняются).
REVIEW_RISKS = ("prod", "money", "customer_data", "security", "canon", "large")
# Класс Codex (ADR 0002): sol-pi — та же модель Codex на другой подписке, класс задаёт семейство sol.
CODEX_FAMILY = "sol"
# Маршрут codex — внешний маршрут координатора (не запись roster): у него нет блока hw_run,
# hw-run его не запускает; программа codex идёт через hw-run записями roster (sol-codex и др.,
# ADR 0004). Семейство маршрута — то же
# объявление класса ADR (Codex = класс sol), а не вывод из имени или строки launch.
CODEX_ROUTE = "codex"
SOL_PI_ROUTE = "sol-pi"
CLAUDE_OPUS_ROUTE = "claude-opus"
GEMINI_NEON_ROUTE = "gemini-4-neon"
OPUS_FAMILY = "opus"
GEMINI_NEON_FAMILY = "gemini-4-neon"
GPT_VENDOR = "gpt"
# Без признаков риска — glm-5.4, agy или sol-pi (ADR 0002): «glm-5.4» — модель с этим именем на любом
# допущенном маршруте, «agy» — программа agy, «sol-pi» — семейство sol. Порядок — правило по
# умолчанию, пока по виду работы мало вердиктов; дальше выбор делает статистика вердиктов.
GLM54_ROUTE = "glm-5.4"
AGY_ROUTE = "agy"
REVIEW_RISKY_ROUTES = (CODEX_ROUTE, SOL_PI_ROUTE)
REVIEW_GPT_RISKY_ROUTES = (CLAUDE_OPUS_ROUTE, GEMINI_NEON_ROUTE)
REVIEW_PLAIN_ROUTES = (GLM54_ROUTE, AGY_ROUTE, SOL_PI_ROUTE)
REVIEW_KIND_DEFAULT = "review"
# Тип ревью-задания в записях хранилища (виды review/check идут по своим типам, #662): только они
# говорят, как агент ревьюит; вердикты его реализаций (тип code/large) ревьюера не поднимают.
REVIEW_TASK_TYPES = ("review", "check")


def review_risk_gates(risks) -> list[str]:
    """Список признаков риска ревю; пустое значение (пустой флаг, пустой элемент списка) и
    неизвестное имя — отказ, значение не повторяется."""
    gates = list(risks or ())
    if any(not str(risk).strip() for risk in gates):
        raise ScoresError("признак риска ревю не может быть пустым; допустимы: " + ", ".join(REVIEW_RISKS))
    if any(risk not in REVIEW_RISKS for risk in gates):
        raise ScoresError("признак риска ревью должен быть одним из: " + ", ".join(REVIEW_RISKS))
    return gates


def _index() -> dict:
    """id модели → семейства: реестр, тот же разворот рецептов, каким объявляет id запуск
    (model_registry.families_by_model). Не читается — ScoresError."""
    import hw_run

    registry = hw_run.model_registry()
    try:
        return registry.families_by_model()
    except registry.RegistryError as exc:
        raise ScoresError(f"реестр семейств не читается: {exc}") from exc


def _families_of(model_id, index: dict | None = None) -> frozenset[str]:
    """Семейства модели — единственная функция (model_registry.family_of_model); вне рецептов
    реестра (токен усилия, чужое имя) — пусто, отказывает вызывающий."""
    import hw_run

    registry = hw_run.model_registry()
    try:
        return registry.family_of_model(model_id, index)
    except registry.RegistryError as exc:
        raise ScoresError(f"реестр семейств не читается: {exc}") from exc


def _vendor_index() -> dict:
    """id модели → семейства вендора (model_registry.vendor_families_by_model)."""
    import hw_run

    registry = hw_run.model_registry()
    try:
        return registry.vendor_families_by_model()
    except registry.RegistryError as exc:
        raise ScoresError(f"реестр семейств не читается: {exc}") from exc


def _vendors_of(model_id, index: dict | None = None) -> frozenset[str]:
    """Семейства вендора модели — единственная функция (model_registry.vendor_of_model)."""
    import hw_run

    registry = hw_run.model_registry()
    try:
        return registry.vendor_of_model(model_id, index)
    except registry.RegistryError as exc:
        raise ScoresError(f"реестр семейств не читается: {exc}") from exc


def _roster() -> dict:
    """Ростер, развёрнутый реестром (записи с материализованными рецептами и алиасы) — тот же вид,
    что у запуска и у оценок."""
    try:
        data = yaml.safe_load(roster_path().read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ScoresError("roster не читается") from exc
    return _expand_roster(data)


def _single_author_scope(author: str, model: str | Sequence[str] | None, index: dict,
                         vendor_index: dict | None = None, *, switched: bool = False
                         ) -> tuple[frozenset[str], frozenset[str]]:
    """Семейства и вендоры одного автора (одной записи (агент, модели, признак смены))."""
    import hw_run

    try:
        entry = hw_run.roster_entry(author)
    except hw_run.HwRunError as exc:
        raise ScoresError("автор не найден в roster") from exc
    try:
        launchable = hw_run.launchable_models(author)
    except hw_run.HwRunError as exc:
        raise ScoresError(str(exc)) from exc
    if not launchable:
        # Строка launch без блока hw_run: названная модель автора не спасает — hw-run не знает,
        # запускал ли этот агент её, сверить не с чем.
        raise ScoresError("семейство автора неизвестно — модель автора не проверить: автор запускается "
                          "не через hw-run (строкой launch), и hw-run не знает, с какой моделью он работал "
                          "(ADR 0002)")
    if model is None:
        selected = tuple(launchable)
    else:
        selected = (model,) if isinstance(model, str) else tuple(model)
        if not selected:
            selected = tuple(launchable)
    if model is None or selected == tuple(launchable) and isinstance(model, (list, tuple)) and not model:
        return (
            frozenset().union(*(_families_of(mid, index) for mid in launchable)),
            frozenset().union(*(_vendors_of(mid, vendor_index) for mid in launchable)),
        )
    allowed = set(launchable)
    if switched and (entry.get("hw_run") or {}).get("cli") == "pi":
        # Смена модели у идущего задания pi принимает ключ любого pi-агента из roster.
        for item in _roster().get("models") or []:
            if isinstance(item, dict) and (item.get("hw_run") or {}).get("cli") == "pi" and isinstance(item.get("id"), str):
                try:
                    allowed.update(hw_run.launchable_models(item["id"]))
                except hw_run.HwRunError:
                    pass
    found: set[str] = set()
    found_vendors: set[str] = set()
    for mid in selected:
        if mid not in allowed:
            raise ScoresError("модель автора не входит в модели, которые агент может запустить через "
                              "hw-run: назовите модель из его рецепта (ADR 0002)")
        families = _families_of(mid, index)
        if not families:
            raise ScoresError("модель автора реестру неизвестна (возможно, назван токен усилия или чужое "
                              "имя): назовите id модели из реестра — независимость ревьюера не проверить "
                              "(ADR 0002)")
        found.update(families)
        found_vendors.update(_vendors_of(mid, vendor_index))
    return frozenset(found), frozenset(found_vendors)


def _author_scope(author: str, model: str | Sequence[str] | None = None,
                  index: dict | None = None, vendor_index: dict | None = None, *,
                  switched: bool = False,
                  author_entries: Sequence[tuple[str, str | Sequence[str] | None, bool]] | None = None
                  ) -> tuple[frozenset[str], frozenset[str]]:
    index = _index() if index is None else index
    vendor_index = _vendor_index() if vendor_index is None else vendor_index
    if author_entries:
        fams: set[str] = set()
        vendors: set[str] = set()
        for agent_id, models, sw in author_entries:
            af, av = _single_author_scope(agent_id, models, index, vendor_index, switched=sw)
            fams.update(af)
            vendors.update(av)
        return frozenset(fams), frozenset(vendors)
    return _single_author_scope(author, model, index, vendor_index, switched=switched)


def author_families(author: str, model: str | Sequence[str] | None = None,
                    index: dict | None = None, *, switched: bool = False,
                    author_entries: Sequence[tuple[str, str | Sequence[str] | None, bool]] | None = None) -> frozenset[str]:
    """Семейства автора (ADR 0002) — по реестру моделей, одним способом. Названа модель (или набор
    моделей задания со сменами, или набор (агент, модели, switched) по всем попыткам задания
    author_entries), — объединение семейств этих моделей, но только из того, что соответствующий
    агент-автор (или смена у pi-задания) может запустить (hw_run.launchable_models). Не названа —
    консервативно все семейства моделей, которые он может запустить (все его рецепты, а имя с алиасом —
    и модели вне ростера, разрешённые реестром). Неизвестная модель, автор вне roster, чужая для
    автора модель и агент без запускаемых через hw-run моделей (строка launch — и с названной
    моделью: не с чем сверить) — отказ: значения из команды не повторяются."""
    return _author_scope(author, model, index, switched=switched, author_entries=author_entries)[0]


def author_vendors(author: str, model: str | Sequence[str] | None = None,
                   vendor_index: dict | None = None, *, switched: bool = False,
                   author_entries: Sequence[tuple[str, str | Sequence[str] | None, bool]] | None = None,
                   index: dict | None = None) -> frozenset[str]:
    """Вендорские семейства автора (ADR 0003) с той же проверкой launchable_models."""
    return _author_scope(author, model, index, vendor_index, switched=switched,
                         author_entries=author_entries)[1]


def _launched_entry(agent: str) -> dict:
    """Запись roster запускаемого агента (plan.agent — после алиаса): её роль, цена, скорость и
    программа — право маршрута на ревью (провайдер и квота плана — тоже её)."""
    import hw_run

    try:
        return hw_run.roster_entry(agent)
    except hw_run.HwRunError as exc:  # план с неизвестным агентом невозможен — отказ, не падение
        raise ScoresError("агент ревьюера не найден в roster") from exc


def _adr_route(cli, model: str, families: frozenset[str], *, gpt_risky: bool = False) -> str | None:
    """Маршрут ADR 0002/0003: при риске GPT — claude-opus/gemini-4-neon; при прочем риске —
    sol-pi (Codex); без риска — sol-pi, agy или glm-5.4."""
    if gpt_risky:
        if OPUS_FAMILY in families:
            return CLAUDE_OPUS_ROUTE
        if GEMINI_NEON_FAMILY in families:
            return GEMINI_NEON_ROUTE
        return None
    if CODEX_FAMILY in families:
        return SOL_PI_ROUTE
    if cli == AGY_ROUTE:
        return AGY_ROUTE
    if isinstance(model, str) and model.rpartition("/")[2] == GLM54_ROUTE:
        return GLM54_ROUTE
    return None


def _reviewer_quota_refusal(plan: dict) -> str | None:
    """Месячный блок и живой лимит плана ревьюера — те же проверки, что у task (_task_plan)."""
    import hw_limits
    import limits as live_limits

    blocks = hw_limits.active()
    for key in (plan.get("resolved_model_id"), plan["quota_key"]):
        if isinstance(key, str):
            reason = hw_limits.reason(key, blocks)
            if reason:
                return reason
    provider = plan.get("quota")
    if not provider:
        return None
    data = live_limits.snapshot()
    if live_limits.assess(provider, data).get("limited"):
        return live_limits.reason(provider, data)
    return None


def review_author_vendors() -> frozenset[str]:
    import hw_run

    return hw_run.model_registry().vendor_families() - {"auto"}


def _owner_exception(agent: str, head: str, author_vendors: list[str], risks: list[str]) -> bool:
    folder = str(Path(__file__).resolve().parents[1])
    if folder not in sys.path:
        sys.path.append(folder)  # append, не insert: тёзки из tools/ не перекрывают модули hw-run
    import hw_review

    try:
        return hw_review.exception_allows(hw_review.owner_exception(head), agent, author_vendors, risks)
    except hw_review.ReviewError as exc:
        raise ScoresError(str(exc)) from exc


def check_exact_reviewer(plan: dict, author_vendors: list[str], risks: list[str],
                         opus_unavailable: bool, head: str | None = None) -> None:
    """Admission for the named hw-review routes, not a picker or substitution policy.
    head — точный коммит папки ревью: только для него действует записанное решение владельца
    (hw_review.owner_exception). Оно снимает правило семейства и риска, не проверку маршрута и роли."""
    agent, cli, model = plan["agent"], plan["cli"], plan["resolved_model_id"]
    families, vendors = _families_of(model), _vendors_of(model)
    same_family = bool(vendors & set(author_vendors))
    excepted = same_family and head is not None and _owner_exception(agent, head, author_vendors, risks)
    if same_family and not excepted:
        raise ScoresError("exact reviewer has the same vendor family as an author (ADR 0003)")
    valid = {
        SOL_PI_ROUTE: cli == "pi" and vendors == {GPT_VENDOR} and CODEX_FAMILY in families,
        AGY_ROUTE: cli == AGY_ROUTE and vendors == {"gemini"},
        GEMINI_NEON_ROUTE: cli == AGY_ROUTE and vendors == {"gemini"} and GEMINI_NEON_FAMILY in families,
        "glm-oc": cli == "opencode2" and vendors == {"glm"} and model.rpartition("/")[2] == GLM54_ROUTE,
    }
    if not valid.get(agent):
        raise ScoresError("exact reviewer does not resolve to its admitted native route")
    if risks and not excepted:
        if GPT_VENDOR not in author_vendors and agent != SOL_PI_ROUTE:
            raise ScoresError("high-risk non-GPT change requires the Codex review class (ADR 0003)")
        if GPT_VENDOR in author_vendors:
            if agent != GEMINI_NEON_ROUTE:
                raise ScoresError("high-risk GPT change requires Claude Opus or Gemini Neon (ADR 0003)")
            if "claude" not in author_vendors and not opus_unavailable:
                raise ScoresError("Gemini Neon is an Opus fallback: declare --opus-unavailable (ADR 0003)")
    if route_refusal(_launched_entry(agent), "review", "review", model=model):
        raise ScoresError("exact reviewer is ineligible under the runner role/cost policy")


def reviewer_refusal(agent: str, author: str, risks=(), *, plan: dict | None = None,
                     author_model: str | Sequence[str] | None = None, author_switched: bool = False,
                     author_entries: Sequence[tuple[str, str | Sequence[str] | None, bool]] | None = None,
                     index: dict | None = None, vendor_index: dict | None = None,
                     check_quota: bool = False) -> str | None:
    """Причина, по которой агент не годится ревьюером правки автора (ADR 0002/0003), или None."""
    import hw_run

    if agent == CODEX_ROUTE:
        return (f"{CODEX_ROUTE} — внешний маршрут координатора, не запись roster: через hw-run не запускается; "
                "ревьюером задания бывает запись roster (sol-codex, sol-pi; ADR 0002/0004)")
    if plan is None:
        try:
            # тот же план, что у запуска рискованного ревью: рецепт и уровень high (confirmed_only)
            plan = hw_run.resolve_plan(agent, task_mode="review", confirmed_only=bool(risks))
        except hw_run.HwRunError as exc:
            # реестр запуска: выключена, платная, вне программы, нужен --fast-ok — без команд-подсказок
            return str(exc).split(". Добавить: ", 1)[0].split(". Включить: ", 1)[0]
    model = plan["resolved_model_id"]
    families = _families_of(model, index)
    vendors = _vendors_of(model, vendor_index)
    shown = ", ".join(sorted(families))
    if not families:
        return (f"семейство модели ревьюера {agent} реестру неизвестно — независимость ревьюера "
                f"не проверить (ADR 0002)")
    auth_fams, auth_vendors = _author_scope(
        author, author_model, index, vendor_index,
        switched=author_switched, author_entries=author_entries,
    )
    gpt_risky = bool(risks) and GPT_VENDOR in auth_vendors
    route = _adr_route(plan["cli"], model, families, gpt_risky=gpt_risky)
    if risks and gpt_risky and route not in REVIEW_GPT_RISKY_ROUTES:
        return (f"риск ({', '.join(risks)}): правки GPT ревьюит только Claude Opus "
                f"(opus-claude, opus-agy, opus-cursor) или Gemini 4 Neon (gemini-4-neon); "
                f"{agent} — семейство {shown} (ADR 0003)")
    if risks and gpt_risky and route == GEMINI_NEON_ROUTE and plan["agent"] != GEMINI_NEON_ROUTE:
        # неон у нескольких записей: при риске GPT его запускает только выделенная запись
        # gemini-4-neon (как exact-допуск), не agy с той же моделью
        return (f"риск ({', '.join(risks)}): правки GPT через Gemini 4 Neon ревьюит только запись "
                f"gemini-4-neon; {agent} — другая запись с той же моделью (ADR 0003)")
    if risks and not gpt_risky and CODEX_FAMILY not in families:
        return (f"риск ({', '.join(risks)}): ревью только класс Codex — codex или sol-pi (семейство sol); "
                f"{agent} — семейство {shown} (ADR 0002)")
    if not risks and route is None:
        return (f"без признаков риска ревьюер — glm-5.4, agy или sol-pi (ADR 0002); {agent} "
                f"(семейство {shown}) не входит")
    # Право на ревью — тот же предикат, что у прямого запуска (_check_route): роль читается у
    # запускаемой модели (route_role_gap с model=), платный и быстрый маршрут — по записи агента
    # (вариант Б, 30.11: одно правило во всех путях — glm-pi --model glm-5.4 и запуск, и --reviews).
    reason = route_refusal(_launched_entry(plan["agent"]), "review", "review", model=model)
    if reason is not None:
        return (f"{agent} с моделью {model} не допущен к режиму review — {reason} "
                f"(роль, платный или быстрый маршрут — решение владельца 28.10)")
    same_vendors = vendors & auth_vendors
    if not families.isdisjoint(auth_fams) or same_vendors:
        overlap = ", ".join(sorted(same_vendors or (families & auth_fams) or families))
        return f"ревьюер {agent} — то же семейство моделей, что автор ({overlap}): отказ (ADR 0002/0003)"
    if check_quota:
        quota_reason = _reviewer_quota_refusal(plan)
        if quota_reason:
            return quota_reason
    return None


def check_reviewer(agent: str, author: str, risks=(), *, plan: dict | None = None,
                   author_model: str | Sequence[str] | None = None, author_switched: bool = False,
                   author_entries: Sequence[tuple[str, str | Sequence[str] | None, bool]] | None = None) -> None:
    """Проверка ревьюера задания (task --task-mode review --reviews-author…): риск, роль и семейство
    автора — reviewer_refusal, отказ — ScoresError с причиной. Внешний маршрут codex — не запись
    roster: ревьюер задания обязан быть маршрутом roster (ADR 0002). plan — итоговый план запуска (подмена и
    --model меняют модель); без плана — запуск по умолчанию, какой разрешает реестр. author_model —
    модель или набор моделей (со сменами), с которыми работал автор: семейства автора по ним, иначе —
    все, что он может запустить."""
    reason = reviewer_refusal(agent, author, review_risk_gates(risks), plan=plan,
                              author_model=author_model, author_switched=author_switched,
                              author_entries=author_entries)
    if reason is not None:
        raise ScoresError(reason)
    if agent == GEMINI_NEON_ROUTE and risks:
        # ADR 0003: Neon — запасной. Пока подбор называет Claude Opus, Neon при риске GPT не допускается (#733)
        try:
            route = pick_reviewer(author, risks, author_model=author_model, author_switched=author_switched,
                                  author_entries=author_entries)[0][0]
        except NoReviewer:  # другая ошибка подбора (журнал не читается) — не доказательство, что Opus недоступен
            route = None
        if route == CLAUDE_OPUS_ROUTE:
            raise ScoresError("правки GPT с риском ревьюит Claude Opus, пока он доступен: gemini-4-neon — "
                              "запасной (ADR 0003)")


def _default_model(entry: dict) -> str | None:
    """Модель запуска агента по умолчанию — его рецепт реестром (probe_plan: тот же id, что даст
    resolve_plan без --model/--effort), чтобы узнать маршрут ADR до гейтов запуска; рецепта нет — None."""
    import hw_run

    block = entry.get("hw_run") or {}
    if not block.get("cli") or not block.get("models"):
        return None
    registry = hw_run.model_registry()
    try:
        return registry.probe_plan(block)["resolved_model_id"]
    except (registry.RegistryError, KeyError, TypeError, ValueError, AttributeError):
        return None


def _review_verdicts(agent: str, kind: str, records: list[dict]) -> list[dict]:
    """Вердикты ревью-заданий агента по виду работы — выбор ревьюера без риска."""
    return [r for r in records if r.get("kind") == "verdict" and r.get("agent") == agent
            and r.get("work_kind") == kind and r.get("task_type") in REVIEW_TASK_TYPES]


def _carries(entry: dict, route: str, index: dict, *, gpt_risky: bool = False) -> bool:
    """Маршрут ADR, которым была бы модель запуска агента по умолчанию, — именно этот."""
    if route == GEMINI_NEON_ROUTE and entry.get("id") != GEMINI_NEON_ROUTE:
        return False
    model = _default_model(entry)
    return (model is not None
            and _adr_route(entry["hw_run"].get("cli"), model, _families_of(model, index),
                           gpt_risky=gpt_risky) == route)


def _reviewer_priority(entry: dict, order: int) -> tuple[int, int]:
    priority = (entry.get("priority") or {}).get("reviewer")
    return (int(priority) if isinstance(priority, int) and not isinstance(priority, bool) else 999, order)


PAID_REPLACEMENT_ONLY = "платный: только замена названным агентам или явный --agent"  # решение владельца 23.12


def pick_reviewer(author: str, risks=(), kind: str | None = None, *, codex_limit: bool = False,
                  author_model: str | Sequence[str] | None = None, author_switched: bool = False,
                  author_entries: Sequence[tuple[str, str | Sequence[str] | None, bool]] | None = None,
                  records: list[dict] | None = None, scoring: dict | None = None,
                  now: float | None = None) -> tuple[tuple, str, list]:
    """Ядро «hw-run review-pick» без печати: ((маршрут, агент|None), причина, отклонённые).
    Записи заданий с нечитаемым файлом решения (#754) отфильтрованы: их вердикты не
    доводят статистику вида до выбора ревьюера."""
    import hw_run

    gates = review_risk_gates(risks)
    if kind is not None and kind not in WORK_KINDS:
        raise ScoresError("неизвестный вид работы; допустимы: " + ", ".join(WORK_KINDS))
    kind = kind or REVIEW_KIND_DEFAULT
    index = _index()
    vendor_index = _vendor_index()
    author_fams, auth_vendors = _author_scope(
        author, author_model, index, vendor_index,
        switched=author_switched, author_entries=author_entries,
    )
    gpt_risky = bool(gates) and GPT_VENDOR in auth_vendors
    scoring = scoring if scoring is not None else load_scoring(warn=_warn)
    auth_records = read_records() if records is None else records
    records, _ = calc_records(auth_records)  # статистика не видит нечитаемые решения
    now = time.time() if now is None else now
    data = _roster()
    aliases = data.get("hw_run_aliases") or {}
    # каждый маршрут — один раз: устаревший алиас не второй кандидат того же маршрута
    candidates = [e for e in data.get("models") or []
                  if isinstance(e, dict) and isinstance(e.get("hw_run"), dict)
                  and e["hw_run"].get("cli") != "hermes"  # PAID_REPLACEMENT_ONLY
                  and (e.get("id") not in aliases or aliases[e["id"]] == e["id"])]
    viable: list[tuple] = []  # (маршрут, агент|None)
    rejected: list[dict] = []
    routes = (REVIEW_GPT_RISKY_ROUTES if gpt_risky else REVIEW_RISKY_ROUTES) if gates else REVIEW_PLAIN_ROUTES
    for route in routes:
        if route == CODEX_ROUTE:
            reason = None
            if codex_limit:
                reason = "лимит Codex"
            elif CODEX_FAMILY in author_fams or GPT_VENDOR in auth_vendors:
                reason = f"то же семейство моделей, что автор ({CODEX_FAMILY}) — отказ (ADR 0002)"
            if reason:
                rejected.append({"route": route, "reason": reason})
            else:
                viable.append((route, None))
            continue
        carriers = [entry for _, entry in sorted(
            ((i, entry) for i, entry in enumerate(candidates)
             if _carries(entry, route, index, gpt_risky=gpt_risky)),
            key=lambda pair: _reviewer_priority(pair[1], pair[0]),
        )]
        admitted = [entry for entry in carriers
                    if route_allowed(entry, "review", "review", model=_default_model(entry) or route)]
        for entry in admitted:
            agent = str(entry["id"])
            if codex_limit and (entry.get("hw_run") or {}).get("cli") == CODEX_ROUTE:
                rejected.append({"route": route, "agent": agent, "reason": "лимит Codex"})
                continue
            # Сбой входа (auth) без успеха (инцидент 14.12): недавний сбой — тот же отказ,
            # что у подбора (auth_excluded, алиасы ростера разрешаются внутри); причина
            # видна в отклонениях, следующий допустимый ревьюер предлагается.
            if auth_excluded(agent, auth_records, now):
                rejected.append({"route": route, "agent": agent,
                                 "reason": "сбой входа (auth) без успешного запуска после него"})
                continue
            try:  # план запуска: при риске confirmed_only выбирает другой уровень, а с ним и имя модели
                plan = hw_run.resolve_plan(agent, task_mode="review", confirmed_only=bool(gates))
            except hw_run.HwRunError:
                plan = None  # причину назовёт reviewer_refusal
            if plan and catalog_gone(plan["cli"], plan.get("provider"), (plan["resolved_model_id"],), now):
                rejected.append({"route": route, "agent": agent, "reason": CATALOG_GONE})
                continue
            reason = reviewer_refusal(agent, author, gates, plan=plan, author_model=author_model,
                                      author_switched=author_switched, author_entries=author_entries,
                                      index=index, vendor_index=vendor_index, check_quota=True)
            if reason:
                rejected.append({"route": route, "agent": agent, "reason": reason})
            else:
                viable.append((route, agent))
        if carriers and not admitted:
            # ни один носитель маршрута не ревьюер ни для какого автора — одной строкой
            names = ", ".join(sorted(str(entry["id"]) for entry in carriers))
            rejected.append({"route": route, "reason": (
                f"нет допущенного к review маршрута «{route}» ({names}: роль, платный или быстрый "
                f"маршрут — решение владельца 28.10)")})
    if not viable:
        raise NoReviewer("нет допустимого ревьюера: "
                          + "; ".join(f"{r['route']}: {r['reason']}" for r in rejected))
    if gates:
        route, agent = viable[0]
        if gpt_risky:
            label = "Claude Opus" if route == CLAUDE_OPUS_ROUTE else "Gemini 4 Neon"
            reason = (f"риск ({', '.join(gates)}), автор GPT — кросс-семейное ревью "
                      f"{label} (ADR 0003)")
        else:
            reason = (f"класс Codex обязателен при риске ({', '.join(gates)}): ADR 0002"
                      if route == CODEX_ROUTE else
                      f"лимит Codex — замена классом Codex: та же модель на другой подписке "
                      f"(ADR 0002); риск ({', '.join(gates)})")
        return (route, agent), reason, rejected
    # Без риска: вид работы выбирает статистика вердиктов после накопления.
    best, best_score, best_n = None, None, 0
    for route, agent in viable:
        score, n = key_score(_review_verdicts(agent, kind, records),
                             scoring["half_life_days"], scoring["min_samples"], now)
        if score is not None and (best_score is None or score > best_score):
            best, best_score, best_n = (route, agent), score, n
    if best is not None:
        below = "" if best_score >= scoring["threshold"] else f" (ниже порога {scoring['threshold']})"
        return best, (f"статистика вердиктов по виду «{kind}»: доля ПРИНЯТО {best_score:.2f}"
                      f"{below}, n={best_n} — лучший из допустимых"), rejected
    route, agent = viable[0]
    return ((route, agent),
            f"мало вердиктов по виду «{kind}» — правило по умолчанию: маршрут {route}, "
            f"агент {agent} (распределение по видам работы накопит статистика вердиктов)",
            rejected)


def suggest_choice(task_type: str, scoring: dict | None = None, entries: list[dict] | None = None,
                   records: list[dict] | None = None, returns: int = 0,
                   prefer_speed: bool = False, now: float | None = None,
                   detail: dict | None = None, launch_id=None) -> tuple[tuple[str, str, str | None], str]:
    """Ядро выбора «hw-run suggest» без печати: ((агент, модель, уровень), причина).
    Единственный источник выбора для CLI suggest и для строки «первая ступень сейчас»
    в stats --report (возврат Codex: первая ступень лестницы — не то, что выбирает
    suggest): одна лестница, одни записи оценок, один порог. Записи заданий с нечитаемым
    файлом решения (#754) отфильтрованы в единой точке входа (calc_records); причина
    называет их число.
    Отказ — ScoresError с причиной (модели без агента — с причинами отсечения).
    Оценивается ровно та четвёрка (агент, модель, уровень, тип), которую советуем (C4);
    у четвёрки мало данных — подстраховка оценкой модели в этом типе с пометкой в
    причине. Идём по ladder[T]: первая связка с оценкой ≥ порога; «мало данных» тоже
    проходит (малая выборка не повод эскалировать); все ниже порога — последняя
    (сильнейшая), без агента нужной роли — отказ (C5). --returns N при N ≥ 2
    пропускает дешёвую ступень, с которой начались возвраты.
    Цена принятого результата (04.12.2026): ступень, прошедшая порог качества,
    уступает следующей только когда попыток на принятую (attempts_per_accepted) у неё
    хуже на больше scoring.rework_margin и обе стороны известны; цена неизвестна —
    порядок лестницы сохраняется с пометкой в причине; следующая ступень ниже порога
    качества или без агента роли не берётся никогда. Пропуск идёт по цепочке соседних
    ступеней: каждая следующая сравнивается так же.
    С --prefer-speed: среди связок выше порога качества выбирается быстрая (см.
    _speed_choice); кандидатов нет — обычный выбор по лестнице.
    detail (авто-выбор `--agent auto`, hw_run) — заполняется по месту: below_threshold
    (выбрана сильнейшая связка ниже порога, не ступень выше порога) и skips (строки
    «модель: агент — причина» для ступеней без агента); без него поведение прежнее."""
    scoring = scoring if scoring is not None else load_scoring(warn=_warn)
    ladder = scoring["ladder"].get(task_type)
    if not ladder:
        raise ScoresError(f"в scoring.ladder нет моделей для типа {task_type}")
    if detail is not None:
        detail["below_threshold"] = False
    skips: list[str] | None = [] if detail is not None else None
    if entries is None:
        data = _expand_roster(yaml.safe_load(roster_path().read_text(encoding="utf-8")) or {})
        entries = data.get("models") or []
    auth_records = read_records() if records is None else records
    records, unreadable = calc_records(auth_records)  # только статистика фильтрует решения
    now = time.time() if now is None else now
    if prefer_speed:
        picked = _speed_choice(ladder[1:] if returns >= 2 else ladder, entries, records, task_type, scoring,
                               now=now, auth_records=auth_records, launch_id=launch_id)
        if picked is not None:
            return _with_effort_reason(entries, *picked)
    by_key: dict = {}
    by_model: dict = {}
    for record in records:
        if record.get("kind") not in ("run", "verdict") or record.get("work_kind") == "council":
            continue  # ответы совета (#672) подсказку не меняют
        if record.get("task_type") == task_type:
            by_model.setdefault(record.get("model"), []).append(record)
        by_key.setdefault(record_key(record), []).append(record)

    def evaluate(model: str) -> tuple[str | None, str | None, float | None, int, bool]:
        """Оценка ровно той четвёрки (агент, модель, уровень, тип), которую советуем (C4);
        у четвёрки мало данных — подстраховка оценкой модели в этом типе, пометка в причине.
        Последний элемент — считается ли оценка по модели в целом, а не по связке."""
        agent, effort = pick_agent_and_effort(entries, model, task_type, records=records, skips=skips,
                                             now=now, auth_records=auth_records, launch_id=launch_id)
        if agent is None:
            return agent, effort, None, 0, False
        score, n = key_score(by_key.get((agent, model, effort, task_type), []),
                             scoring["half_life_days"], scoring["min_samples"], now)
        if score is not None:
            return agent, effort, score, n, False
        whole, _ = key_score(by_model.get(model, []),
                                   scoring["half_life_days"], scoring["min_samples"], now)
        if whole is not None:
            return agent, effort, whole, n, True
        return agent, effort, None, n, False

    start = 1 if returns >= 2 else 0  # после 2 возвратов — следующая по лестнице
    chosen, reason = None, None
    # цена принятого результата по ключам (04.12.2026): попыток на принятую цепочку
    prices, _ = attempts_per_accepted(records, scoring["half_life_days"],
                                      scoring["min_samples"], now)
    margin = scoring.get("rework_margin", DEFAULT_SCORING["rework_margin"])
    skipped: list[str] = []  # причины пропуска дешёвых ступеней по цене
    index = start
    while chosen is None and index < len(ladder):
        model = ladder[index]
        agent, effort, score, n, whole_model = evaluate(model)
        if agent is None:
            index += 1
            continue  # модели нет в roster (не бывает после фильтра) — не рекомендуется
        if score is None:
            chosen, reason = (agent, model, effort), f"мало данных (n={n} < {scoring['min_samples']}) — идём по лестнице"
            break
        if score < scoring["threshold"]:
            index += 1
            continue
        base = (
            f"у связки мало данных (n={n} < {scoring['min_samples']}), оценка модели в целом "
            f"{score:.2f} ≥ порога {scoring['threshold']}"
            if whole_model else
            f"оценка {score:.2f} ≥ порога {scoring['threshold']}"
        )
        # дешёвая ступень прошла порог качества: сравнение цены принятого со следующей
        # ступенью — она тоже должна быть выше порога и с агентом роли, иначе не берётся
        note = None
        if index + 1 < len(ladder):
            next_agent, next_effort, next_score, _, _ = evaluate(ladder[index + 1])
            if (next_agent is not None and next_score is not None
                    and next_score >= scoring["threshold"]):
                here = prices.get((agent, model, effort, task_type))
                there = prices.get((next_agent, ladder[index + 1], next_effort, task_type))
                if here is None or there is None:
                    note = "цена принятого результата: данных мало — порядок лестницы сохранён"
                elif here - there > margin:
                    skipped.append(
                        f"ступень {model} пропущена по цене: попыток на принятую {here:.1f} "
                        f"против {there:.1f} при допуске {margin:g}")
                    index += 1
                    continue
                else:
                    note = (f"цена: попыток на принятую {here:.1f} против {there:.1f} у следующей — "
                            f"разница не больше допуска {margin:g}")
        reason = base if note is None else f"{base}; {note}"
        if skipped:
            reason = "; ".join(skipped + [reason])
        chosen = (agent, model, effort)
        break
    if chosen is None:  # у всех оценка ниже порога — сильнейшая доступная
        for strongest in reversed(ladder):
            agent, effort, score, n, _ = evaluate(strongest)
            if agent is not None:
                break
        if agent is None:  # C5: запасной вариант без агента — понятный отказ, не агент=None
            role = "reviewer" if task_type in ("check", "review") else "worker"
            cut = "; ".join(dict.fromkeys(skips or []))
            raise ScoresError(
                f"для ступени {ladder[-1]} нет агента с ролью {role} — подсказка невозможна"
                + (f"; отсечены: {cut}" if cut else ""))
        chosen = (agent, strongest, effort)
        reason = f"все ниже порога {scoring['threshold']} — сильнейшая лестницы (n={n})"
        if detail is not None:
            detail["below_threshold"] = True
    if unreadable:  # (#754) неизвестное видно в причине, а не молча выпадает из цены
        reason = (f"{reason}; файлов решения нечитаемо: {len(unreadable)} — "
                  f"исход этих заданий неизвестен")
    return _with_effort_reason(entries, chosen, reason)


def cmd_suggest(task_type: str, returns: int = 0, out=print, prefer_speed: bool = False) -> None:
    """hw-run suggest --task-type T [--returns N] [--prefer-speed]: только печатает, ничего
    не запускает. Выбор — suggest_choice: общий с «первой ступенью сейчас» в stats
    --report, без дублирования логики."""
    (agent, model, effort), reason = suggest_choice(
        task_type, returns=returns, prefer_speed=prefer_speed)
    out(f"hw-run suggest: агент={agent} модель={model} уровень={effort or '-'} ({task_type}) — {reason}")


# --- подсказка связки по виду работы (#669) -------------------------------------------------------

# Порог выборки «стандарт вида работы» (#669): столько заданий вида с записанным комплектом
# (школой) и вердиктом нужно, чтобы данные считались достаточными. Меньше — подсказка даёт
# безопасный вариант (полный комплект, школа по умолчанию) с явной пометкой. Константа, а не
# конфиг: порог доверия решению — предмет спеки #659 («стандартом становятся только по
# данным»), им не рулят из yaml в обход ревью.
KIND_STANDARD_MIN_SAMPLES = 10


def _return_shares(window: list[bool]) -> tuple[Fraction | None, Fraction | None]:
    """(доля возвратов в предыдущем окне, в последнем) по заданиям в порядке времени (#669):
    выборка пополам, точные доли. Пустая половина — None: правило из неё не вывести."""
    middle = len(window) // 2
    prev, last = window[:middle], window[middle:]
    return ((Fraction(sum(prev), len(prev)) if prev else None),
            (Fraction(sum(last), len(last)) if last else None))


def kind_standard(records: list[dict], kind: str, field: str,
                  min_samples: int = KIND_STANDARD_MIN_SAMPLES,
                  allowed: frozenset | set | None = None) -> dict:
    """Стандарт вида работы по полю «kit»/«school» (#669): измеряется только то, что было
    в реальных заданиях. Выборка — запуски вида в его штатном режиме (review/check — review,
    остальные — implementation: hw-run task иначе их не запускает) с записанным значением поля
    и вердиктом задания (effective_verdict; pr_sequence не считается: «влито» не мнение
    ревьюера); allowed — только запускаемые значения, если задан. Значение — лучшая по доле
    принятых (при равенстве — больше заданий, затем по имени). Стандарт подтверждён
    (enough), когда у САМОГО этого значения заданий ≥ min_samples и его доля возвратов в
    последнем окне не выше предыдущего (_return_shares): одна удачная оценка не становится
    стандартом за счёт чужой выборки. Иначе value None, а n и доли (лучшего значения)
    остаются в ответе для объяснения. Записи заданий с нечитаемым файлом решения (#754)
    отфильтрованы: effective_verdict файл нечитаемого задания не читает. Ничего не запускает."""
    import hw_run  # лениво: SAFE_ID_RE живёт там, hw_scores не импортирует hw_run на уровне модуля
    records, _ = calc_records(records)  # (#754) нечитаемое решение — effective_verdict его не читает
    mode = "review" if kind in ("review", "check") else "implementation"
    judged: list[tuple[float, str, bool]] = []  # (время, значение, возврат)
    for record in records:
        if (record.get("kind") != "run" or record.get("work_kind") != kind
                or record.get("task_mode") != mode
                or not isinstance(record.get("ts"), (int, float)) or isinstance(record["ts"], bool)
                or not isinstance(record.get("job_id"), str)
                or not hw_run.SAFE_ID_RE.fullmatch(record["job_id"])):
            continue
        value = record.get(field)
        if not isinstance(value, str) or not value or (allowed is not None and value not in allowed):
            continue  # записи до комплектов/школ («неизвестно») и чужие значения не измеряются
        verdict = effective_verdict(record["job_id"], records)
        if verdict is None or verdict.get("source") == "pr_sequence":
            continue
        judged.append((float(record["ts"]), value, verdict.get("verdict") == "return"))
    judged.sort(key=lambda item: item[0])
    counted: dict[str, list[int]] = {}  # значение -> [возвратов, заданий]
    for _, value, is_return in judged:
        counted.setdefault(value, [0, 0])
        counted[value][0] += is_return
        counted[value][1] += 1
    best = min(counted, key=lambda name: (-Fraction(counted[name][1] - counted[name][0], counted[name][1]),
                                          -counted[name][1], name)) if counted else None
    own = [is_return for _, value, is_return in judged if value == best]  # окна — по самому значению
    prev, last = _return_shares(own)
    enough = (len(own) >= min_samples and prev is not None and last is not None and last <= prev)
    share = (Fraction(counted[best][1] - counted[best][0], counted[best][1]) if best else None)
    return {"value": best if enough else None, "enough": enough, "n": len(own),
            "share": share, "prev": prev, "last": last}


def _standard_reason(std: dict, kind: str, min_samples: int, safe_label: str) -> str:
    """Объяснение части связки: подтверждённый стандарт, растущие возвраты или мало данных."""
    if std["enough"]:
        return (f"принято {float(std['share']):.0%} на n={std['n']}, возвраты не растут "
                f"({float(std['prev']):.0%} → {float(std['last']):.0%}) — стандарт вида {kind}")
    if std["n"] < min_samples:  # малая выборка — первой: рост возвратов на двух оценках не довод
        return f"мало данных (n={std['n']} < {min_samples}) — {safe_label} (безопасный вариант)"
    if std["prev"] is not None and std["last"] is not None and std["last"] > std["prev"]:
        return (f"доля возвратов растёт ({float(std['prev']):.0%} → {float(std['last']):.0%}) "
                f"— {safe_label} (безопасный вариант)")
    return f"мало данных (n={std['n']} < {min_samples}) — {safe_label} (безопасный вариант)"


def suggest_bundle(kind: str, scoring: dict | None = None, entries: list[dict] | None = None,
                   records: list[dict] | None = None, returns: int = 0, prefer_speed: bool = False,
                   min_samples: int = KIND_STANDARD_MIN_SAMPLES) -> dict:
    """Ядро `hw-run suggest --kind` без печати (#669): связка исполнитель+комплект+школа
    по виду работы (#662) и накопленным оценкам. Исполнитель — suggest_choice по типу из
    вида (KIND_TASK_TYPE): одна лестница, один порог. Комплект и школа — kind_standard;
    данных мало или возвраты растут — безопасный вариант: полный комплект и школа по
    умолчанию с явной пометкой (low_data). Комплект — только доступный программе исполнителя
    (kits_for_cli), школа — только известная (SCHOOLS): советуется то, что можно запустить.
    Записи заданий с нечитаемым файлом решения (#754) отфильтрованы до обеих частей —
    ни исполнитель, ни стандарты их не видят. Ничего не запускает — выбор остаётся за
    оркестратором."""
    import hw_run  # лениво: данные запуска у hw_run, обратного импорта на уровне модуля нет
    if entries is None:
        data = _expand_roster(yaml.safe_load(roster_path().read_text(encoding="utf-8")) or {})
        entries = data.get("models") or []
    auth_records = read_records() if records is None else records
    records, _ = calc_records(auth_records)  # только статистика фильтрует решения
    task_type = KIND_TASK_TYPE[kind]
    (agent, model, effort), executor_reason = suggest_choice(
        task_type, scoring=scoring, entries=entries, records=auth_records,
        returns=returns, prefer_speed=prefer_speed)
    cli = next((str((entry.get("hw_run") or {}).get("cli") or "") for entry in entries
                if entry.get("id") == agent), "")
    kit = kind_standard(records, kind, "kit", min_samples,
                        allowed=frozenset(hw_run.kits_for_cli(cli) if cli else (hw_run.DEFAULT_KIT,)))
    school = kind_standard(records, kind, "school", min_samples, allowed=frozenset(hw_run.SCHOOLS))
    kit_value = kit["value"] or hw_run.DEFAULT_KIT
    school_value = school["value"] or hw_run.DEFAULT_SCHOOL
    return {
        "kind": kind, "task_type": task_type,
        "agent": agent, "model": model, "effort": effort, "executor_reason": executor_reason,
        "kit": kit_value, "kit_enough": kit["enough"],
        "kit_reason": _standard_reason(kit, kind, min_samples, "полный комплект"),
        "school": school_value, "school_enough": school["enough"],
        "school_reason": _standard_reason(school, kind, min_samples,
                                          f"школа по умолчанию {hw_run.DEFAULT_SCHOOL}"),
        "low_data": not kit["enough"] or not school["enough"],
    }


def cmd_suggest_kind(kind: str, returns: int = 0, prefer_speed: bool = False,
                     as_json: bool = False, out=print) -> None:
    """hw-run suggest --kind <вид работы> [--returns N] [--prefer-speed] [--json] (#669):
    печатает связку исполнитель+комплект+школа и объяснение каждой части; при малой выборке
    — явная пометка и безопасный вариант. Ничего не запускает, hw-run task сам не меняет."""
    bundle = suggest_bundle(kind, returns=returns, prefer_speed=prefer_speed)
    if as_json:
        out(json.dumps(bundle, ensure_ascii=False))
        return
    out(f"hw-run suggest: агент={bundle['agent']} модель={bundle['model']} "
        f"уровень={bundle['effort'] or '-'} комплект={bundle['kit']} школа={bundle['school']} ({kind})")
    out(f"  исполнитель: {bundle['executor_reason']}")
    out(f"  комплект: {bundle['kit_reason']}")
    out(f"  школа: {bundle['school_reason']}")
