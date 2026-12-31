"""hw_events: общий журнал проблем hw-run с жёстким потолком памяти и диска.

Один журнал — ${XDG_STATE_HOME:-~/.local/state}/hw-run/events/events.jsonl (0600,
одна JSON-строка на событие). hw_run пишет в него в трёх точках: финализация задания,
отказ запуска (_launch_failed) и потерянное задание (runner_gone/process_gone).
append_event никогда не поднимает исключение: сбой журнала не меняет исход задания.

Потолок: запись потоковая (append одной строки под flock, ничего не держим в памяти),
ротация по размеру (events.1.jsonl … events.<max_files>.jsonl — итого не больше
(max_files + 1) × max_bytes на диске) и по сроку (retention_days — при ротации).
Дедупликация: signatures.json — sig → {count, first, last, class, reason, sample, jobs},
не больше max_signatures записей, вытеснение самых старых по last, обновление под тем
же flock, что и строка события. Сводка (summary) — один проход по файлам генератором:
топ сигнатур, доля отказов по агенту и модели, медиана и p95 elapsed_s (выборка-
резервуар, чтобы память не росла).

Секреты вычищаются до записи единой для всего ядра чисткой hw_redact.redact (та же
логика, что у hw_run_view.redact: Bearer, секретные присваивания с их многострочными
значениями, пароль в URL, PEM, длинные токены);
answer, prompt и env в журнал не попадают никогда — их просто нет в записи.
Конфиг — необязательный $XDG_CONFIG_HOME/hw-run/events.json; значения проверяются
и зажимаются в разумные границы, битый конфиг — значения по умолчанию.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import random
import re
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

import hw_redact

# --- границы -------------------------------------------------------------------------------------

DEFAULTS = {
    "max_bytes": 1 << 20,        # размер events.jsonl до ротации
    "max_files": 5,              # ротированных файлов, итого ≤ (max_files + 1) × max_bytes
    "retention_days": 14,        # старые ротированные файлы удаляются при ротации
    "max_signatures": 500,       # записей в signatures.json, вытеснение по last
    "slow_s": 1800,              # elapsed_s больше порога — класс slow
}
CLAMPS = {
    "max_bytes": (4096, 64 << 20),
    "max_files": (1, 50),
    "retention_days": (1, 365),
    "max_signatures": (1, 10_000),
    "slow_s": (1, 30 * 24 * 3600),
}
TAIL_LIMIT = 2048        # stderr_tail в записи события, БАЙТ UTF-8
SAMPLE_LIMIT = 120       # нормализованный образец в подписи
SIG_LEN = 12             # знаков sha1 в подписи
SIG_FILE_LIMIT = 1 << 20  # signatures.json больше — считаем повреждённым и начинаем заново
JOBS_KEPT = 5            # примеров job_id на подпись
RESERVOIR = 1000         # размер выборки для p95
LOCK_WAIT_S = 2.0        # попытки flock; дольше — событие не записано, задание не страдает
RC_LIMIT = 10_000

_SAFE_FIELD_RE = re.compile(r"[A-Za-z0-9._/:#@ -]{1,96}")
_JOBID_RE = re.compile(r"\bjob-\S+")
_PATH_RE = re.compile(r"(?:/[\w.\-]+){2,}")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{8,}\b")
_NUM_RE = re.compile(r"\d+")


def _now() -> float:
    return time.time()


# --- пути ----------------------------------------------------------------------------------------


_DIR_CACHE: dict[str, str] = {"base": None, "dir": ""}


def _events_dir_str() -> str:
    """Каталог журнала строкой. Кэшируется по значению окружения: горячий путь записи
    не должен строить Path-объекты на каждый append — их повторный разбор удерживает
    память (найдено потолочным тестом), поэтому внутри записи только строки и os.*."""
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.environ.get("HOME") or str(Path.home()), ".local", "state"
    )
    if _DIR_CACHE["base"] != base:
        _DIR_CACHE["base"] = base
        _DIR_CACHE["dir"] = str(Path(base) / "hw-run" / "events")
    return _DIR_CACHE["dir"]


def events_dir() -> Path:
    return Path(_events_dir_str())


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path(os.environ.get("HOME") or Path.home()) / ".config"
    return Path(base) / "hw-run" / "events.json"


# --- конфиг --------------------------------------------------------------------------------------


def load_config() -> dict:
    """Значения из events.json зажимаются в границы CLAMPS; не число — по умолчанию.
    Чтение на строках и os.path: load_config вызывается на каждый append и не должен
    трогать pathlib (повторный разбор путей удерживает память)."""
    cfg = dict(DEFAULTS)
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.environ.get("HOME") or str(Path.home()), ".config"
    )
    try:
        with open(os.path.join(base, "hw-run", "events.json"), "rb") as handle:
            data = json.loads(handle.read(65536).decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(data, dict):
        return cfg
    for key, (low, high) in CLAMPS.items():
        value = data.get(key, DEFAULTS[key])
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            value = DEFAULTS[key]
        cfg[key] = int(min(max(int(value), low), high))
    return cfg


# --- форма значения ------------------------------------------------------------------------------


def _field(value) -> str | None:
    """Строка из безопасных знаков, ≤ 96: то, что попадает в запись, читается без сюрпризов."""
    if not isinstance(value, str) or not value:
        return None
    return value if _SAFE_FIELD_RE.fullmatch(value) else None


def _number(value, low: float, high: float) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if low <= value <= high else None


def _ensure_private_dir(path: str) -> None:
    """Создать недостающее с 0700; существующий каталог — только свой и закрытый.
    Горячий путь записи работает на строках и os.*, без pathlib: разбор Path-объектов
    на каждый append даёт лишние разборы и удержания памяти."""
    missing = []
    cursor = path
    while not os.path.exists(cursor) and not os.path.islink(cursor):
        missing.append(cursor)
        cursor = os.path.dirname(cursor)
    for directory in reversed(missing):
        try:
            os.mkdir(directory, mode=0o700)
        except FileExistsError:
            pass  # соседний писатель создал первым; проверка ниже всё равно смотрит владельца и режим
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise PermissionError(errno.EACCES, "events directory is not private and owned")


def _ensure_private_file_fd(dir_path: str, name: str, flags: int, mode: int) -> int:
    """Открыть файл 0600 в приватном каталоге без симлинков и жёстких линков.
    path через dir_fd, так что подмена после проверки не работает."""
    _ensure_private_dir(dir_path)
    dir_fd = os.open(dir_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fd = os.open(name, flags, mode, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
        os.close(fd)
        raise PermissionError(errno.EACCES, "events file is not private and owned")
    return fd


def _lock_events(d: str) -> int:
    """Стабильный lock-файл журнала (events.lock): мьютекс для проверки размера,
    ротации, записи строки и обновления сигнатур. Сам не ротируется, поэтому
    соседние писатели всегда спорят об одном и том же иноде — раньше каждая
    сторона блокировала ротируемый файл, и запись плюс ротация гонялись."""
    fd = _ensure_private_file_fd(
        d, "events.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise
            time.sleep(0.05)


def _open_events_file(path: str) -> int:
    """Файл журнала 0600 без симлинков и жёстких линков, на append. path — строка.
    Без flock: мьютексом служит стабильный events.lock (см. _lock_events)."""
    return _ensure_private_file_fd(
        os.path.dirname(path), os.path.basename(path),
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
    )


# --- класс, нормализация, подпись, секреты -------------------------------------------------------


def problem_class(result: dict, slow_s: float) -> str:
    """Класс проблемы: failed, refused, cancelled, stalled, timeout, model_mismatch,
    effort_mismatch, truncated, empty_answer, partial, slow, launch_error, lost, ok. Конкретная
    причина важнее общей: reason=limit остаётся failed (провайдер, не обрезка), reason=cancelled —
    отмена координатором, не дефект, а ok с долгим elapsed_s — slow. Статус partial —
    честная частичная работа с самоотчётом: не ok и не failed (классификатор плагина даёт
    degraded/partial)."""
    reason = result.get("reason")
    reason = reason if isinstance(reason, str) and reason else None
    status = result.get("status")
    if status == "refused":
        return "refused"
    if reason == "cancelled":
        return "cancelled"
    if reason == "launch_error":
        return "launch_error"
    if reason in ("runner_gone", "process_gone"):
        return "lost"
    if reason == "stalled":
        return "stalled"
    if reason == "timeout":
        return "timeout"
    if reason in ("model_mismatch", "model_unverified"):
        return "model_mismatch"
    if reason in ("effort_mismatch", "effort_unverified"):
        return "effort_mismatch"
    if reason == "empty_answer":
        return "empty_answer"
    if reason == "timeout_partial":
        return "truncated"
    if status == "partial":  # частичная работа с самоотчётом: не ok и не failed, повтора нет
        return "partial"
    if status == "ok":
        if result.get("complete") is False:
            return "truncated"
        elapsed = result.get("elapsed_s")
        return "slow" if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and elapsed > slow_s else "ok"
    return "failed"


def normalize_text(text: str) -> str:
    """Пути, числа, hex и uuid — в placeholder: одна и та же ошибка на разных данных
    даёт одну подпись, а образец остаётся читабельным."""
    text = _JOBID_RE.sub("<job>", text)
    text = _PATH_RE.sub("<path>", text)
    text = _UUID_RE.sub("<id>", text)
    text = _HEX_RE.sub("<hex>", text)
    text = _NUM_RE.sub("N", text)
    return " ".join(text.split())


def scrub_secrets(text: str) -> str:
    """Единая для всего ядра чистка секретов: hw_redact.redact (та же логика,
    что hw_run_view.redact). Второй копии регулярок не держать."""
    return hw_redact.redact(text)


def clamp_utf8(text: str, limit: int) -> str:
    """Обрезка по БАЙТАМ UTF-8 без разрыва символа (делегируется hw_redact)."""
    return hw_redact.clamp_utf8(text, limit)


def signature(cls: str, reason, tail: str) -> str:
    body = normalize_text(f"{cls}|{reason or ''}|{tail}")
    return hashlib.sha1(body.encode("utf-8")).hexdigest()[:SIG_LEN]


# --- запись --------------------------------------------------------------------------------------


def release_sha(path: Path) -> str | None:
    """Only trust a full revision marker from this launcher's release tree."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            value = stream.read(43).strip()
        return value.decode("ascii") if re.fullmatch(rb"[0-9a-f]{40}", value) else None
    except OSError:
        return None


RELEASE_SHA = release_sha(Path(__file__).resolve().parents[2] / "RELEASE_SHA")


def append_event(result: dict) -> bool:
    """Дописать событие. Никогда не поднимает: сбой журнала — одна строка в stderr,
    исход задания не меняется. Возвращает True, если строка записана."""
    try:
        result = result if isinstance(result, dict) else {}
        cfg = load_config()
        cls = problem_class(result, cfg["slow_s"])
        raw_tail = result.get("stderr_tail")
        tail = raw_tail if isinstance(raw_tail, str) else ""
        if cls == "ok":
            tail = ""
        else:
            # Чистка полного текста предшествует любой обрезке: иначе теряется начало PEM.
            tail = clamp_utf8(scrub_secrets(tail), TAIL_LIMIT)
        reason = result.get("reason")
        reason = reason if isinstance(reason, str) and reason else None
        now = _now()
        ts = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        record = {
            "ts": ts,
            "job_id": _field(result.get("job_id")),
            **({"release_sha": RELEASE_SHA} if RELEASE_SHA else {}),
            "agent": _field(result.get("agent")),
            "model": _field(result.get("model_key") or result.get("model")),
            "mode": _field(result.get("mode")),
            **{key: _field(result[key]) for key in ("school", "preset") if key in result},
            "work_kind": _field(result.get("work_kind")),
            **({"model_switch_recorded": True}
               if result.get("model_switches") or result.get("model_switch_incomplete") else {}),
            "status": _field(result.get("status")),
            "reason": reason,
            "rc": _number(result.get("rc"), -RC_LIMIT, RC_LIMIT),
            "elapsed_s": _number(result.get("elapsed_s"), 0, CLAMPS["slow_s"][1]),
            "class": cls,
            "sig": signature(cls, reason, tail),
            "stderr_tail": tail,
        }
        # гарантия размера: строка события вместе с переводом строки не больше
        # max_bytes/4 (учёт экранирования JSON — по фактической длине; при нехватке
        # места хвост ужимается)
        budget = max(0, cfg["max_bytes"] // 4 - 1)
        while True:
            line_len = len(json.dumps(record, ensure_ascii=False).encode("utf-8"))
            if line_len <= budget:
                break
            tail_len = len(record["stderr_tail"].encode("utf-8"))
            if tail_len == 0:
                break  # без хвоста не влезает — поля записи сами длиннее бюджета
            room = max(0, budget - (line_len - tail_len))
            record["stderr_tail"] = clamp_utf8(record["stderr_tail"], room)
        _write_event(record, cfg, now)
        return True
    except Exception as exc:  # журнал не ломает задание, даже когда сломан сам
        print(f"hw-run warning: событие не записано ({type(exc).__name__})", file=sys.stderr)
        return False


_ROTATED_RE = re.compile(r"events\.\d+\.jsonl\Z")


def _rotate(d: str, cfg: dict) -> None:
    """events.jsonl → events.1.jsonl → …; лишнее и старше retention_days — удалить.
    d — строка каталога."""
    current = os.path.join(d, "events.jsonl")
    for k in range(cfg["max_files"] - 1, 0, -1):
        src, dst = os.path.join(d, f"events.{k}.jsonl"), os.path.join(d, f"events.{k + 1}.jsonl")
        if os.path.exists(src):
            os.replace(src, dst)
    if os.path.exists(current):
        os.replace(current, os.path.join(d, "events.1.jsonl"))
    deadline = _now() - cfg["retention_days"] * 86400
    with os.scandir(d) as scan:
        for entry in scan:
            try:
                if _ROTATED_RE.fullmatch(entry.name) and entry.stat(follow_symlinks=False).st_mtime < deadline:
                    os.unlink(entry.path)
            except OSError:
                pass


def _write_event(record: dict, cfg: dict, now: float) -> None:
    d = _events_dir_str()
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    # одна блокировка на всё: проверка размера, ротация, запись и сигнатуры — под
    # стабильным events.lock; ротация под ним не теряет строки соседних писателей
    lock_fd = _lock_events(d)
    try:
        path = os.path.join(d, "events.jsonl")
        try:
            size = os.stat(path).st_size
        except OSError:
            size = 0
        if size + len(line) > cfg["max_bytes"]:
            _rotate(d, cfg)
        fd = _open_events_file(path)
        try:
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            _update_signatures(d, cfg, record, now)
        finally:
            os.close(fd)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _update_signatures(d: str, cfg: dict, record: dict, now: float) -> None:
    """sig → счётчик. ok не считается: подписи нужны для проблем. Пишется под тем же
    flock, что и строка события, поэтому счётчики соседних писателей не теряются."""
    if record["class"] == "ok":
        return
    path = os.path.join(d, "signatures.json")
    data = _read_signatures(path)
    sig = record["sig"]
    entry = data.get(sig) if isinstance(data.get(sig), dict) else {}
    entry.setdefault("count", 0)
    entry.setdefault("first", now)
    entry["count"] = int(entry["count"]) + 1
    entry["last"] = max(float(entry.get("last") or now), now)
    entry["class"] = record["class"]
    entry["reason"] = record["reason"]
    entry["sample"] = normalize_text(record["stderr_tail"])[:SAMPLE_LIMIT]
    jobs = entry.get("jobs") if isinstance(entry.get("jobs"), list) else []
    if record["job_id"] and record["job_id"] not in jobs:
        jobs.append(record["job_id"])
    entry["jobs"] = jobs[-JOBS_KEPT:]
    data[sig] = entry
    while len(data) > cfg["max_signatures"]:
        oldest = min(data, key=lambda key: float(data[key].get("last") or 0))
        del data[oldest]
    dir_fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        tmp = f"signatures.json.{os.getpid()}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(tmp, flags, 0o600, dir_fd=dir_fd)
        try:
            os.write(fd, json.dumps(data, ensure_ascii=False).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, "signatures.json", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def _read_signatures(path: str) -> dict:
    try:
        st = os.stat(path)
        if st.st_size > SIG_FILE_LIMIT:
            return {}
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return {}
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# --- чтение и сводка -----------------------------------------------------------------------------


def _rot_index(path: Path) -> int:
    m = re.fullmatch(r"events\.(\d+)\.jsonl", path.name)
    return int(m.group(1)) if m else 0


def iter_events(hours: float | None = None):
    """Генератор записей от новых к старым; файл целиком не держится в памяти."""
    d = events_dir()
    cutoff = _now() - hours * 3600 if hours else None
    paths = [d / "events.jsonl"]
    try:
        rotated = sorted(
            (p for p in d.glob("events.*.jsonl") if p.is_file()),
            key=_rot_index,
            reverse=True,
        )
    except OSError:
        rotated = []
    for path in [*paths, *rotated]:
        try:
            with open(path, "rb") as handle:
                for raw in handle:
                    try:
                        record = json.loads(raw.decode("utf-8", errors="replace"))
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    if cutoff is not None:
                        ts = _parse_ts(record.get("ts"))
                        if ts is None or ts < cutoff:
                            continue
                    yield record
        except OSError:
            continue


def _parse_ts(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class _Reservoir:
    """Выборка-резервуар фиксированного размера: p95 по ограниченной памяти."""

    def __init__(self, cap: int = RESERVOIR):
        self.cap = cap
        self.items: list[float] = []
        self.n = 0
        self._rnd = random.Random(0)  # фиксированный зерно: одинаковые данные — одинаковая сводка

    def add(self, value: float) -> None:
        self.n += 1
        if len(self.items) < self.cap:
            self.items.append(value)
            return
        j = self._rnd.randint(0, self.n - 1)
        if j < self.cap:
            self.items[j] = value

    def values(self) -> list[float]:
        return self.items


def summary(hours: float = 24.0, limit: int = 10) -> dict:
    """Один проход по журналу: топ сигнатур проблем, доля отказов по агенту и модели
    (доля событий с классом не ok), медиана и p95 elapsed_s. Отмена координатором
    (class=cancelled или reason=cancelled — старые записи до 14 дней) — не дефект:
    не в problems, не в failures, отдельное поле cancelled."""
    sigs: dict[str, dict] = {}
    agents: dict[str, dict] = {}
    models: dict[str, dict] = {}
    elapsed = _Reservoir()
    total = ok = cancelled = 0
    for record in iter_events(hours=hours):
        total += 1
        cls = record.get("class")
        cls = cls if isinstance(cls, str) and cls else "failed"
        reason = record.get("reason")
        is_cancel = cls == "cancelled" or (isinstance(reason, str) and reason == "cancelled")
        if cls == "ok":
            ok += 1
        elif is_cancel:
            cancelled += 1
        ev = record.get("elapsed_s")
        ev = float(ev) if isinstance(ev, (int, float)) and not isinstance(ev, bool) and ev >= 0 else None
        if ev is not None:
            elapsed.add(ev)
        for key, store in (("agent", agents), ("model", models)):
            name = record.get(key)
            if isinstance(name, str) and name:
                slot = store.setdefault(name, {"events": 0, "failures": 0})
                slot["events"] += 1
                if cls != "ok" and not is_cancel:
                    slot["failures"] += 1
        if cls != "ok" and not is_cancel:
            sig = record.get("sig")
            if isinstance(sig, str) and sig:
                slot = sigs.setdefault(sig, {
                    "sig": sig, "class": cls, "reason": record.get("reason"),
                    "count": 0, "elapsed_sum": 0.0, "jobs": [], "sample": "",
                })
                slot["count"] += 1
                slot["elapsed_sum"] = round(slot["elapsed_sum"] + (ev or 0.0), 3)
                if not slot["sample"]:
                    tail_text = record.get("stderr_tail")
                    if isinstance(tail_text, str) and tail_text:
                        # образец для брифа ночного цикла: нормализованный, почищенный, ≤ 1 КБ;
                        # потребитель обязан оградить его как данные, не инструкции
                        slot["sample"] = clamp_utf8(normalize_text(scrub_secrets(tail_text)), 1024)
                job = record.get("job_id")
                if isinstance(job, str) and job and job not in slot["jobs"]:
                    slot["jobs"] = (*slot["jobs"], job)[-JOBS_KEPT:]
    values = sorted(elapsed.values())
    top = sorted(sigs.values(), key=lambda s: (-s["count"], -s["elapsed_sum"]))[: max(1, int(limit))]
    for slot in top:
        slot["jobs"] = list(slot["jobs"])
    return {
        "hours": float(hours),
        "total": total,
        "ok": ok,
        "cancelled": cancelled,
        "problems": total - ok - cancelled,
        "top_signatures": top,
        "agents": _with_share(agents),
        "models": _with_share(models),
        "elapsed_s": {
            "median": median(values) if values else None,
            "p95": values[math.ceil(0.95 * len(values)) - 1] if values else None,
            "samples": len(values),
        },
    }


def timing(*, agent: str, model: str, mode: str, kind: str, hours: float) -> dict:
    """Historical wall time through the runner verdict for a comparable cohort."""
    filters = {"agent": agent, "model": model, "mode": mode, "work_kind": kind}
    elapsed = _Reservoir()
    matching = 0
    for record in iter_events(hours=hours):
        if any(record.get(key) != value for key, value in filters.items()):
            continue
        matching += 1
        if record.get("status") != "ok" or record.get("class") not in ("ok", "slow"):
            continue
        if record.get("model_switch_recorded"):
            continue
        duration = record.get("elapsed_s")
        if type(duration) in (int, float) and 0 < duration <= CLAMPS["slow_s"][1]:
            elapsed.add(duration)

    values = sorted(elapsed.values())
    minimum = 10
    return {
        **filters,
        "hours": hours,
        "matching_events": matching,
        "observations": elapsed.n,
        "samples": len(values),
        "minimum_observations": minimum,
        "p50_s": median(values) if len(values) >= minimum else None,
        "p90_s": values[math.ceil(0.90 * len(values)) - 1] if len(values) >= minimum else None,
    }


def format_timing(data: dict) -> str:
    cohort = " / ".join(data[key] for key in ("agent", "model", "mode", "work_kind"))
    count = (f"{data['observations']} измерений успешных запусков "
             f"из {data['matching_events']} событий")
    header = f"{cohort}, последние {data['hours']:g} ч, {count}"
    if data["p50_s"] is None:
        return f"{header}. Для диапазона нужно хотя бы {data['minimum_observations']} измерений."
    return (f"{header}. До вердикта запуска: p50 {data['p50_s'] / 60:.1f} мин, "
            f"p90 {data['p90_s'] / 60:.1f} мин. Проверки после запуска и приёмка отдельно.")


def _with_share(store: dict) -> dict:
    return {
        name: {**slot, "share": round(slot["failures"] / slot["events"], 4)}
        for name, slot in sorted(store.items())
    }


def format_summary(data: dict) -> str:
    """Короткий текст для человека; машины читают `hw-run events summary --json`."""
    lines = [
        f"Журнал {data['hours']}ч: событий {data['total']}, ok {data['ok']}, "
        f"проблем {data['problems']}, отмен {data['cancelled']}",
    ]
    if data["top_signatures"]:
        lines.append("Топ сигнатур:")
        for slot in data["top_signatures"][:10]:
            lines.append(
                f"  {slot['sig']} {slot['class']} {slot.get('reason') or '-'} ×{slot['count']}"
            )
    for title, store in (("Доля отказов по агентам", data["agents"]), ("Доля отказов по моделям", data["models"])):
        if store:
            body = ", ".join(f"{name}: {slot['share']:.0%} ({slot['failures']}/{slot['events']})" for name, slot in store.items())
            lines.append(f"{title}: {body}")
    elapsed = data["elapsed_s"]
    if elapsed["samples"]:
        lines.append(f"elapsed_s: медиана {elapsed['median']}, p95 {elapsed['p95']} (n={elapsed['samples']})")
    return "\n".join(lines)
