"""hw_duties: реестр регулярных дел и сторож просрочек (задача TruthSource #189).

Один декларативный реестр — config/regular-duties.yaml этого чекаута (формат описан
в README tools/hw-run, раздел «Реестр регулярных дел»). Своего планировщика нет:
созревшие дела выполняет существующий ночной цикл — `hw-run night` в начале цикла
вызывает `hw-run duties run`; второй таймер не заводится. Сторож (`hw-run duties
check`) сверяет реестр с отметками последних результатов и предупреждает владельца:
overdue (успеха нет дольше every + запас, включая «ни разу не запускалось» —
молчание не считается успехом), failed (последний запуск неуспешен: код, таймаут
или не появилась квитанция), over_limit (накопитель перерос предел: размер или число *.md верхнего
уровня), consumer_missing (потребитель не найден или накопитель заявлен без
потребителя; загрузчик такие реестры не пускает — проверки в check остаются
на случай правки состояния мимо загрузчика), state_unreadable (файл состояния дела
есть, но не прочитан — вместо ложных overdue/failed), found (дело с findings: true
отработало и напечатало находку: текст stdout и есть тревога; другой текст - новая
тревога, даже если прежняя ещё не закрыта).

Накопители — верхний ключ accumulators реестра: журналы, очереди и долги,
которые не являются выходом дела (задача TruthSource #193). У записи имя
(уникальное и не совпадающее с именами дел), ровно одно из path или where,
предел limit и потребитель — ДЕЛО реестра, которое накопитель разбирает.
check мерит только path-накопители (верхний уровень, как у дел); где живёт
where-накопитель (например, задачи GitHub), в check не меряется — сети там нет.

Сток тревог — подставляемая команда (ключ sink.cmd реестра или --sink-cmd; по
умолчанию `orca worktree set --worktree <sink.worktree> --comment <текст>
--unread`, где <текст> — тревога поверх прежнего комментария карточки, прочитанного
через `orca worktree show --json`; нечитаемая карточка отменяет отправку: чужой
текст не затирается). Чтение-слияние-запись комментария карточки идёт под flock
на ~/.local/state/hw-run/duties/sink.lock (каталог 0700, домашний — из passwd;
замок открывается без следования симлинкам и не блокируется на FIFO, ожидание
замка до SINK_LOCK_TIMEOUT_S, не дождался — отказ стока: сторож
оставляет тревоги в pending и возвращает ошибку, которую будит OnFailure
юнита; утренняя строка итога ночи возвращает код 1): сторож дел и утренняя
строка итога ночи сериализуются одним замком и не затирают комментарий
друг друга. Доставка принимает абсолютный срок программы (deadline,
time.monotonic): перед ожиданием замка, show и set остаток пересчитывается
до него; вызов без срока (сторож дел) сохраняет прежние таймауты замка и
стока. Одно сообщение на набор новых тревог: повтор уже отправленного
набора не шлётся. С 22:00 до 07:00 Europe/Paris новые не-прод тревоги копятся в pending
и уходят одним сообщением на первом после 07:00 вызове check; тревоги дел с
prod=true отправляются сразу в любое время. Отправка считается состоявшейся только
при коде 0 стока: не принятый сток остаётся в pending и повторяется следующим check.

Состояние — JSON в $XDG_STATE_HOME/hw-run/duties/ (0600): <имя>.json на дело
(последний запуск, код, время, хеш квитанции), alerts.json — отложенные и
отправленные тревоги. Битое состояние принимается за пустое со строкой в stderr.
Время в функции передаётся параметром now (тестируемость), живое время берёт
только CLI. Запуск дела — subprocess с таймаутом (duty.timeout_s, по умолчанию
DEFAULT_TIMEOUT_S), каталог запуска — корень этого чекаута; таймаут и любой сбой
запуска считаются неуспехом дела, а не молчанием.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

PARIS = ZoneInfo("Europe/Paris")
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REGISTRY = REPO_ROOT / "config" / "regular-duties.yaml"

SPAN_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
MIN_EVERY_S = 3600                    # реестр — для дел от часовых; чаще не нужно
MAX_EVERY_S = 365 * SPAN_UNITS["d"]
OVERDUE_GRACE_S = SPAN_UNITS["d"]     # запас сверх every: один пропущенный ночной цикл не тревожит
DEFAULT_TIMEOUT_S = 900.0
FINDING_MAX = 6000                    # знаков находки в тревоге (карточка держит 10000)
REPORT_NOTE_MAX = 500                 # знаков вывода дела с report: true в ночном отчёте
FINDING_READ_MAX = 1024 * 1024        # байт stdout, по которым считается ключ находки
MAX_TIMEOUT_S = 6 * 3600
SINK_TIMEOUT_S = 60.0
SINK_LOCK_TIMEOUT_S = 10.0          # ожидание замка стока: дольше — отказ доставки
# Предел комментария карточки — наш: сам Orca предела не ставит (проверено по
# его CLI-схеме, comment — просто строка). Прежние 4000 съедали реальный пакет
# тревог (3704 знака) двумя ночными строками поверх; 10000 держит пакет,
# ночные строки и запас, ограничивая рост карточки.
CARD_COMMENT_MAX = 10000             # тревога целиком, хвост прежнего комментария обрезается
CLIP_MARK = "…обрезано"              # видимый хвост нового текста: ничего не пропадает молча
SENT_TTL_S = 7 * SPAN_UNITS["d"]      # отправленная неделю назад тревога снова считается новой
NIGHT_START_HOUR, NIGHT_END_HOUR = 22, 7
ALERTS_FILE = "alerts.json"
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
DUTY_KEYS = {"name", "every", "command", "expect", "output", "consumer", "limit", "timeout_s",
             "prod", "once_per_night", "findings", "report"}
EXPECT_KEYS = {"rc", "receipt"}
SINK_KEYS = {"cmd", "worktree"}
LIMIT_KEYS = {"path", "max_bytes", "max_files"}
ACC_KEYS = {"name", "path", "where", "limit", "consumer"}
ACC_LIMIT_KEYS = {"max_bytes", "max_files", "max_open"}


class DutiesError(Exception):
    """Реестр или сток заданы неверно: понятный отказ до любых действий."""


class SinkUnreadable(DutiesError):
    """Умолчательный сток не прочитал прежний комментарий карточки: отправка
    отменена (затирание чужого текста хуже задержки), тревога остаётся в pending."""


def _now() -> float:
    return time.time()


# --- реестр --------------------------------------------------------------------------------------


def parse_every(text) -> int:
    """«7d» → секунды; единица обязательна, коридор от часа до года."""
    if not isinstance(text, str):
        raise DutiesError(f"every: ожидалась строка вида «7d», получено {type(text).__name__}")
    match = re.fullmatch(r"(\d+)([smhd])", text.strip())
    if not match:
        raise DutiesError(f"every: ожидалась строка вида «7d», получено {text!r}")
    seconds = int(match.group(1)) * SPAN_UNITS[match.group(2)]
    if not MIN_EVERY_S <= seconds <= MAX_EVERY_S:
        raise DutiesError(f"every {text}: вне коридора "
                          f"{MIN_EVERY_S // 3600} ч … {MAX_EVERY_S // SPAN_UNITS['d']} сут")
    return seconds


def _nonempty_str(value, what: str, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise DutiesError(f"{where}: {what} — непустая строка")
    return value


def _checked_positive(limit: dict, keys, where: str) -> None:
    for key in keys:
        if key not in limit:
            continue
        value = limit[key]  # ключ есть, значения нет (`max_files:`) — тоже отказ
        if (isinstance(value, bool)
                                  or not isinstance(value, int) or value <= 0):
            raise DutiesError(f"{where}: limit.{key} — целое > 0")


def _load_duty(raw, index: int) -> dict:
    where = f"дело #{index}"
    if not isinstance(raw, dict):
        raise DutiesError(f"{where}: ожидался объект с ключами {', '.join(sorted(DUTY_KEYS))}")
    name = raw.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise DutiesError(f"{where}: name — латиница/цифры/._- до 64 знаков, получено {name!r}")
    where = f"дело {name!r}"
    extra = sorted(set(raw) - DUTY_KEYS)
    if extra:
        raise DutiesError(f"{where}: неизвестные ключи {', '.join(extra)}; "
                          f"известные: {', '.join(sorted(DUTY_KEYS))}")
    try:
        every_s = parse_every(raw.get("every"))
    except DutiesError as exc:
        raise DutiesError(f"{where}: {exc}") from exc
    command = raw.get("command")
    if not (isinstance(command, list) and command and all(isinstance(a, str) and a for a in command)):
        raise DutiesError(f"{where}: command — непустой список строк-аргументов")
    expect = raw.get("expect") or {}
    if not isinstance(expect, dict):
        raise DutiesError(f"{where}: expect — объект с ключами {', '.join(sorted(EXPECT_KEYS))}")
    extra = sorted(set(expect) - EXPECT_KEYS)
    if extra:
        raise DutiesError(f"{where}: expect: неизвестные ключи {', '.join(extra)}")
    want_rc = expect.get("rc")
    if want_rc is not None and (isinstance(want_rc, bool) or not isinstance(want_rc, int)):
        raise DutiesError(f"{where}: expect.rc — целое число")
    receipt = _nonempty_str(expect.get("receipt"), "expect.receipt (путь квитанции)", where)
    if want_rc is None and receipt is None:
        want_rc = 0  # ожидание не задано: результат — код 0
    timeout_s = raw.get("timeout_s", DEFAULT_TIMEOUT_S)
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) \
            or not 0 < timeout_s <= MAX_TIMEOUT_S:
        raise DutiesError(f"{where}: timeout_s — секунды от 1 до {MAX_TIMEOUT_S}")
    prod = raw.get("prod", False)
    if not isinstance(prod, bool):
        raise DutiesError(f"{where}: prod — булево")
    once_per_night = raw.get("once_per_night", False)
    if not isinstance(once_per_night, bool) or (once_per_night and every_s != SPAN_UNITS["d"]):
        raise DutiesError(f"{where}: once_per_night — булево, true требует every: 1d")
    findings = raw.get("findings", False)
    if not isinstance(findings, bool):
        raise DutiesError(f"{where}: findings — булево")
    report = raw.get("report", False)
    if not isinstance(report, bool):
        raise DutiesError(f"{where}: report — булево")
    limit = raw.get("limit")
    if limit is not None:
        if not isinstance(limit, dict):
            raise DutiesError(f"{where}: limit — объект с ключами {', '.join(sorted(LIMIT_KEYS))}")
        extra = sorted(set(limit) - LIMIT_KEYS)
        if extra:
            raise DutiesError(f"{where}: limit: неизвестные ключи {', '.join(extra)}")
        lpath = _nonempty_str(limit.get("path"), "limit.path (путь накопителя)", where)
        max_bytes = limit.get("max_bytes")
        max_files = limit.get("max_files")
        _checked_positive(limit, ("max_bytes", "max_files"), where)
        if lpath is None or (max_bytes is None and max_files is None):
            raise DutiesError(f"{where}: limit требует path (строка) и хотя бы один "
                              f"из max_bytes, max_files (целое > 0)")
        limit = {"path": lpath}
        if max_bytes is not None:
            limit["max_bytes"] = max_bytes
        if max_files is not None:
            limit["max_files"] = max_files
    return {
        "name": name,
        "every_s": every_s,
        "command": command,
        "expect_rc": want_rc,
        "expect_receipt": receipt,
        "output": _nonempty_str(raw.get("output"), "output", where),
        "consumer": _nonempty_str(raw.get("consumer"), "consumer", where),
        "limit": limit,
        "timeout_s": float(timeout_s),
        "prod": prod,
        "once_per_night": once_per_night,
        "findings": findings,
        "report": report,
    }


def _load_accumulator(raw, duty_names: set[str], index: int) -> dict:
    """Накопитель реестра: не выход дела, а журнал/очередь/долг с потребителем."""
    where = f"накопитель #{index}"
    if not isinstance(raw, dict):
        raise DutiesError(f"{where}: ожидался объект с ключами {', '.join(sorted(ACC_KEYS))}")
    name = raw.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise DutiesError(f"{where}: name — латиница/цифры/._- до 64 знаков, получено {name!r}")
    where = f"накопитель {name!r}"
    extra = sorted(set(raw) - ACC_KEYS)
    if extra:
        raise DutiesError(f"{where}: неизвестные ключи {', '.join(extra)}; "
                          f"известные: {', '.join(sorted(ACC_KEYS))}")
    path = _nonempty_str(raw.get("path"), "path (путь накопителя)", where)
    where_text = _nonempty_str(raw.get("where"), "where (где живёт накопитель)", where)
    if (path is None) == (where_text is None):
        raise DutiesError(f"{where}: нужен ровно один из path или where")
    limit = raw.get("limit")
    if limit is None:
        raise DutiesError(f"{where}: без limit (предела размера) накопитель не проходит")
    if not isinstance(limit, dict):
        raise DutiesError(f"{where}: limit — объект с ключами {', '.join(sorted(ACC_LIMIT_KEYS))}")
    extra = sorted(set(limit) - ACC_LIMIT_KEYS)
    if extra:
        raise DutiesError(f"{where}: limit: неизвестные ключи {', '.join(extra)}")
    _checked_positive(limit, ACC_LIMIT_KEYS, where)
    if path is not None:
        if "max_open" in limit:
            raise DutiesError(f"{where}: limit.max_open — только для where-накопителей")
        if "max_bytes" not in limit and "max_files" not in limit:
            raise DutiesError(f"{where}: для path-накопителя limit требует "
                              f"max_bytes и/или max_files (целое > 0)")
    else:
        if "max_bytes" in limit or "max_files" in limit:
            raise DutiesError(f"{where}: max_bytes/max_files — только для path-накопителей; "
                              f"для where-накопителя limit требует max_open")
        if "max_open" not in limit:
            raise DutiesError(f"{where}: для where-накопителя limit требует max_open")
    consumer = _nonempty_str(raw.get("consumer"), "consumer (дело, которое разбирает)", where)
    if not consumer:
        raise DutiesError(f"{where}: без потребителя (consumer) накопитель не проходит")
    if consumer not in duty_names:
        raise DutiesError(f"{where}: потребитель {consumer!r} не найден среди дел реестра")
    cleaned = {key: limit[key] for key in ("max_bytes", "max_files", "max_open") if key in limit}
    entry = {"name": name, "limit": cleaned, "consumer": consumer}
    if path is not None:
        entry["path"] = path
    else:
        entry["where"] = where_text
    return entry


def load_registry(path=None) -> dict:
    """Читает и проверяет реестр; граница данных — здесь, дальше код доверяет полям."""
    path = Path(path or DEFAULT_REGISTRY)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DutiesError(f"реестр {path} не читается: {exc.strerror or type(exc).__name__}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise DutiesError(f"реестр {path}: YAML не разбирается ({type(exc).__name__})") from exc
    if not isinstance(raw, dict):
        raise DutiesError(f"реестр {path}: ожидался YAML-объект с ключами duties и sink")
    extra = sorted(set(raw) - {"duties", "sink", "accumulators"})
    if extra:
        raise DutiesError(f"реестр {path}: неизвестные ключи {', '.join(extra)}")
    duties_raw = raw.get("duties")
    if not isinstance(duties_raw, list) or not duties_raw:
        raise DutiesError(f"реестр {path}: ключ duties — непустой список дел")
    duties = [_load_duty(entry, i) for i, entry in enumerate(duties_raw, 1)]
    names = [duty["name"] for duty in duties]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise DutiesError(f"реестр {path}: дублирующиеся имена дел: {', '.join(dupes)}")
    known = set(names)
    for duty in duties:
        if duty["limit"] and not duty["consumer"]:
            raise DutiesError(f"реестр {path}: дело {duty['name']!r}: "
                              f"накопитель с limit без потребителя")
        if duty["consumer"] and duty["consumer"] == duty["name"]:
            # Иначе любой накопитель проходит, назвав потребителем себя (ревью #633).
            raise DutiesError(f"реестр {path}: дело {duty['name']!r}: потребитель — "
                              f"само дело; нужен другой, который разбирает накопитель")
        if duty["consumer"] and duty["consumer"] not in known:
            raise DutiesError(f"реестр {path}: дело {duty['name']!r}: потребитель "
                              f"{duty['consumer']!r} не найден в реестре")
    accumulators_raw = raw.get("accumulators") or []
    if not isinstance(accumulators_raw, list):
        raise DutiesError(f"реестр {path}: ключ accumulators — список накопителей")
    accumulators = [_load_accumulator(entry, known, i)
                    for i, entry in enumerate(accumulators_raw, 1)]
    acc_names = [a["name"] for a in accumulators]
    dupes = sorted({n for n in acc_names if acc_names.count(n) > 1})
    if dupes:
        raise DutiesError(f"реестр {path}: дублирующиеся имена накопителей: {', '.join(dupes)}")
    clashes = sorted(set(acc_names) & known)
    if clashes:
        raise DutiesError(f"реестр {path}: имена накопителей совпадают с именами дел: "
                          f"{', '.join(clashes)}")
    sink = raw.get("sink") or {}
    if not isinstance(sink, dict):
        raise DutiesError(f"реестр {path}: sink — объект с ключами {', '.join(sorted(SINK_KEYS))}")
    extra = sorted(set(sink) - SINK_KEYS)
    if extra:
        raise DutiesError(f"реестр {path}: sink: неизвестные ключи {', '.join(extra)}")
    sink_cmd = sink.get("cmd")
    if sink_cmd is not None:
        if not (isinstance(sink_cmd, list) and sink_cmd
                and all(isinstance(a, str) and a for a in sink_cmd)):
            raise DutiesError(f"реестр {path}: sink.cmd — непустой список строк")
    elif _nonempty_str(sink.get("worktree"), "sink.worktree", f"реестр {path}") is None:
        raise DutiesError(f"реестр {path}: sink требует cmd (список) или worktree (строка)")
    return {"path": path, "sink": sink, "duties": duties, "accumulators": accumulators}


# --- время ---------------------------------------------------------------------------------------


def in_night_window(now: float) -> bool:
    """Окно тишины 22:00–07:00 Europe/Paris (в 07:00 утра уже снаружи)."""
    hour = datetime.fromtimestamp(now, PARIS).hour
    return hour >= NIGHT_START_HOUR or hour < NIGHT_END_HOUR


def collection_night(now: float, budget: float = 0):
    """Return the date of the morning ending a 23:00–06:00 Paris window."""
    try:
        local = datetime.fromtimestamp(now, PARIS)
    except (OSError, OverflowError, ValueError):
        return None
    if 6 <= local.hour < 23:
        return None
    morning = local.replace(hour=6, minute=0, second=0, microsecond=0)
    if local.hour >= 23:
        morning += timedelta(days=1)
    return morning.date() if morning.timestamp() - now >= budget else None


def default_state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") \
        or Path(os.environ.get("HOME") or str(Path.home())) / ".local" / "state"
    return Path(base) / "hw-run" / "duties"


# --- состояние дел -------------------------------------------------------------------------------


def _read_json(path: Path) -> tuple[dict | None, str | None]:
    """(данные, предупреждение). Отсутствие файла — не предупреждение."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"{path}: не читается ({exc.strerror or type(exc).__name__})"
    except UnicodeDecodeError:
        return None, f"{path}: не UTF-8 — состояние принято за пустое"
    if not text.strip():
        return None, None
    try:
        data = json.loads(text)
    except ValueError:
        return None, f"{path}: битый JSON — состояние принято за пустое"
    if not isinstance(data, dict):
        return None, f"{path}: ожидался JSON-объект — состояние принято за пустое"
    return data, None


def _write_json(path: Path, data: dict) -> None:
    tmp = path.parent / (path.name + ".tmp")
    payload = (json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    os.replace(tmp, path)


UNREADABLE_KEY = "_unreadable"  # служебный ключ load_state: файл состояния дела не прочитан
STATE_BOUND_KINDS = frozenset({"overdue", "failed", "found"})  # тревоги, выводимые из состояния дела


def load_state(state_dir: Path) -> dict:
    """Состояние дел: <имя>.json из каталога состояния; alerts.json здесь не участвует."""
    directory = Path(state_dir)
    if not directory.is_dir():
        return {}
    state = {}
    for path in sorted(directory.glob("*.json")):
        if path.name == ALERTS_FILE:
            continue
        data, warning = _read_json(path)
        if warning:
            print(warning, file=sys.stderr)
            # Состояние есть, но не прочитано: check не выдаёт его за «ни разу не запускалось»
            # (overdue), а сообщает state_unreadable; due/запуск видят дело как прежде.
            state[path.stem] = {UNREADABLE_KEY: warning}
        elif data:
            state[path.stem] = data
    return state


def _save_duty_state(state_dir: Path, name: str, record: dict) -> None:
    """Запись состояния одного дела под flock: параллельный запуск того же дела
    не теряет чужую запись (последний записавший видит предыдущий файл)."""
    directory = Path(state_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_fd = os.open(directory / f"{name}.lock", os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        prev, warning = _read_json(directory / f"{name}.json")
        if warning:
            print(warning, file=sys.stderr)
        merged = dict(prev or {})
        merged.update(record)
        _write_json(directory / f"{name}.json", merged)
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


# --- какие дела пора запускать -------------------------------------------------------------------


def due(registry: dict, state: dict, now: float) -> list[dict]:
    """Дела, которые пора запускать: попытки не было вовсе или с последнего успеха
    прошло не меньше every. Дело once_per_night запускается один раз за окно."""
    tasks = []
    for duty in registry["duties"]:
        record = state.get(duty["name"])
        if duty.get("once_per_night"):
            night = collection_night(now, duty["timeout_s"])
            started = _timestamp(record, "last_started")
            if night is not None and (started is None or collection_night(started) != night):
                tasks.append(duty)
            continue
        success = _timestamp(record, "last_success")
        if success is None or now - success >= duty["every_s"]:
            tasks.append(duty)
    return tasks


def _timestamp(record, field: str) -> float | None:
    """Числовая отметка времени из состояния; битое значение — как отсутствующее."""
    value = (record or {}).get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


# --- тревоги сторожа -----------------------------------------------------------------------------


def _hours(seconds: float) -> str:
    text = f"{seconds / 3600:.1f}"
    return text.rstrip("0").rstrip(".") or "0"


def _fmt_bytes(size: float) -> str:
    for unit in ("Б", "КиБ", "МиБ", "ГиБ"):
        if size < 1024 or unit == "ГиБ":
            text = f"{size:.1f}".rstrip("0").rstrip(".")
            return f"{text} {unit}"
        size /= 1024
    return f"{size} ГиБ"


def _limit_path(path: str) -> Path:
    """Путь накопителя: «~» раскрывается; относительные пути — от корня чекаута."""
    given = Path(os.path.expanduser(path))
    return given if given.is_absolute() else REPO_ROOT / given


def _accumulator_stats(path: Path) -> tuple[int, int]:
    """(байт, число *.md) накопителя. Файл — его размер и ноль файлов; каталог —
    только верхний уровень: сумма обычных файлов и число *.md, подкаталоги
    (например archive/) не считаются. Путь не читается — (0, 0): отсутствие
    накопителя не тревога."""
    try:
        if not path.is_dir():
            return path.stat().st_size, 0
        size, md = 0, 0
        with os.scandir(path) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    continue
                size += entry.stat(follow_symlinks=False).st_size
                if entry.name.endswith(".md"):
                    md += 1
        return size, md
    except OSError:
        return 0, 0


def _over_limit_alerts(owner: str, limit: dict, prod: bool) -> list[dict]:
    """over_limit-тревоги path-накопителя owner: размер и число *.md верхнего уровня
    тем же способом, что у дел (подкаталоги не считаются); имя владельца в тревоге."""
    size, files = _accumulator_stats(_limit_path(limit["path"]))
    details = []
    if "max_bytes" in limit and size > limit["max_bytes"]:
        details.append(f"{limit['path']}: размер {_fmt_bytes(size)} > "
                       f"{_fmt_bytes(limit['max_bytes'])}")
    if "max_files" in limit and files > limit["max_files"]:
        details.append(f"{limit['path']}: файлов {files} > {limit['max_files']}")
    return [{"duty": owner, "prod": prod, "kind": "over_limit", "detail": detail,
             "key": f"{owner}:over_limit"} for detail in details]


def check(registry: dict, state: dict, now: float) -> list[dict]:
    """Тревоги по реестру и состоянию на момент now; время — параметр, никакого IO
    времени здесь нет (размер накопителя — факт файловой системы, проверяется как есть)."""
    alerts = []
    names = {duty["name"] for duty in registry["duties"]}
    for duty in registry["duties"]:
        st = state.get(duty["name"]) or {}

        def add(kind: str, detail: str, duty=duty) -> None:
            alerts.append({"duty": duty["name"], "prod": duty["prod"], "kind": kind,
                           "detail": detail, "key": f"{duty['name']}:{kind}"})

        if st.get(UNREADABLE_KEY):
            # временная ошибка чтения — отдельная тревога, без ложных overdue/failed
            add("state_unreadable", str(st[UNREADABLE_KEY]))
            st = {}
            skip_runs = True
        else:
            skip_runs = False
        success = _timestamp(st, "last_success")
        if skip_runs:
            pass
        elif success is None:
            if not st.get("last_started"):
                add("overdue", "ни разу не запускалось")
        elif now - success > duty["every_s"] + OVERDUE_GRACE_S:
            add("overdue", f"успеха нет {_hours(now - success)} ч "
                           f"(порог {_hours(duty['every_s'] + OVERDUE_GRACE_S)} ч)")
        if st.get("last_started") and not st.get("last_ok"):
            miss = st.get("last_miss")
            add("failed", "последний запуск неуспешен: "
                          + (miss or f"код {st.get('last_rc')}"))
        finding = st.get("last_finding")
        if duty.get("findings") and isinstance(finding, str) and finding:
            # Последняя состоявшаяся проверка; сбой самой проверки находку не закрывает.
            # Все находки идут в одну карточку: предел делится между такими делами.
            share = FINDING_MAX // sum(bool(d.get("findings")) for d in registry["duties"])
            add("found", _cut_finding(finding, share))
            alerts[-1]["key"] += f":{st.get('last_finding_hash')}"
        limit = duty.get("limit")
        if limit:
            alerts.extend(_over_limit_alerts(duty["name"], limit, duty["prod"]))
        consumer = duty.get("consumer")
        if consumer and consumer not in names:
            add("consumer_missing", f"потребитель {consumer!r} не найден в реестре")
        if duty.get("limit") and not consumer:
            add("consumer_missing", "накопитель с limit без потребителя")
    for acc in registry.get("accumulators") or []:
        # where-накопители не меряются: где они живут, check без сети не видит —
        # за ними следят потребитель и страница здоровья
        if acc.get("path"):
            alerts.extend(_over_limit_alerts(
                acc["name"], {"path": acc["path"], **acc["limit"]}, prod=False))
    return alerts


# --- выполнение созревших дел --------------------------------------------------------------------


def _cut_finding(text: str, limit: int) -> str:
    cut = "… (список обрезан)"
    return text if len(text) <= limit else text[:limit - len(cut)] + cut


def _duty_path(path: str) -> Path:
    """Относительные пути реестра — от корня чекаута, как и cwd запускаемой команды:
    квитанцию пишет дело там, там же её ищет сторож, из любого каталога вызова."""
    given = Path(path)
    return given if given.is_absolute() else REPO_ROOT / given


def _execute(duty: dict, runner=None) -> dict:
    """Запуск команды дела с таймаутом; runner — подмена в тестах."""
    if runner is not None:
        return runner(duty["command"], duty["timeout_s"])
    try:
        # Своя группа процессов: по таймауту гасится всё дерево дела, а не только прямой
        # потомок (внук не переживает таймаут).
        # Файл, а не канал: болтливое дело не встанет на заполненном канале.
        with tempfile.TemporaryFile() if duty.get("findings") or duty.get("report") else contextlib.nullcontext() as out:
            proc = subprocess.Popen(duty["command"], cwd=str(REPO_ROOT), stdin=subprocess.DEVNULL,
                                    stdout=out or subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                rc = _wait_bounded(proc, duty["timeout_s"], out)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                return {"rc": None, "timeout": True}
            if rc is None:
                _kill_group(proc)
                return {"rc": None, "overflow": True}
            if out is None:
                return {"rc": rc}
            out.seek(0)
            stdout = out.read(FINDING_READ_MAX + 1)
            return {"rc": rc, "overflow": len(stdout) > FINDING_READ_MAX,
                    "stdout": stdout[:FINDING_READ_MAX].decode("utf-8", "replace")}
    except OSError as exc:
        return {"rc": None, "error": exc.strerror or type(exc).__name__}


def _wait_bounded(proc: subprocess.Popen, timeout_s: float, out) -> int | None:
    """Код выхода; None - вывод перерос предел, и ждать дальше значит заполнять диск."""
    if out is None:
        return proc.wait(timeout=timeout_s)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            return proc.wait(timeout=max(0.0, min(0.2, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            if os.fstat(out.fileno()).st_size > FINDING_READ_MAX:
                return None
            if time.monotonic() >= deadline:
                raise


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL группе процессов дела (pgid = pid лидера при start_new_session) и
    ожидание лидера; группы уже нет — не ошибка."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _evaluate(duty: dict, result: dict) -> tuple[bool, str | None, str | None]:
    """(успех, причина неуспеха, хеш квитанции) по expect дела."""
    if result.get("timeout"):
        return False, f"таймаут после {duty['timeout_s']:g} с", None
    if result.get("overflow"):  # хвост не прочитан: находка могла остаться в нём
        return False, f"вывод больше {FINDING_READ_MAX} байт", None
    rc = result.get("rc")
    if rc is None:
        return False, f"запуск не состоялся: {result.get('error') or 'неизвестно'}", None
    if duty["expect_rc"] is not None and rc != duty["expect_rc"]:
        return False, f"код {rc} вместо {duty['expect_rc']}", None
    receipt = duty["expect_receipt"]
    if receipt:
        try:
            data = _duty_path(receipt).read_bytes()
        except OSError:
            return False, f"нет квитанции {receipt}", None
        return True, None, hashlib.sha256(data).hexdigest()
    return True, None, None


def run_due(registry: dict, state: dict, now: float, *, state_dir: Path, runner=None,
            skip: frozenset[str] = frozenset()) -> dict:
    """Выполняет созревшие дела, записывает состояние каждого. now — параметр."""
    tasks = [duty for duty in due(registry, state, now) if duty["name"] not in skip]
    taken = {duty["name"] for duty in tasks}
    ran = []
    for duty in tasks:
        result = _execute(duty, runner)
        ok, miss, receipt_hash = _evaluate(duty, result)
        prev = state.get(duty["name"]) or {}
        record = {
            "last_started": now,
            "last_finished": now,
            "last_rc": result.get("rc"),
            "last_timeout": bool(result.get("timeout")),
            "last_ok": ok,
            "last_miss": miss,
            "last_success": now if ok else prev.get("last_success"),
        }
        if ok and duty.get("findings"):
            finding = _one_line(result.get("stdout") or "")
            # Ключ - от полного текста: замена службы за краем обрезки видна как новый набор.
            record["last_finding_hash"] = hashlib.sha256(finding.encode()).hexdigest()[:12]
            record["last_finding"] = _cut_finding(finding, FINDING_MAX)
        if ok:
            record["last_receipt_hash"] = receipt_hash
        elif prev.get("last_receipt_hash") is not None:
            record["last_receipt_hash"] = prev["last_receipt_hash"]
        _save_duty_state(state_dir, duty["name"], record)
        ran.append({"name": duty["name"], "ok": ok, "rc": result.get("rc"),
                    "timeout": bool(result.get("timeout"))})
        note = _one_line(result.get("stdout") or "") if ok and duty.get("report") else ""
        if note:
            ran[-1]["note"] = _cut_finding(note, REPORT_NOTE_MAX)
    skipped = [duty["name"] for duty in registry["duties"] if duty["name"] not in taken]
    return {"ran": ran, "skipped": skipped, "total": len(registry["duties"])}


# --- сток тревог ---------------------------------------------------------------------------------


def _one_line(text) -> str:
    return " ".join(str(text).replace("\0", " ").split())  # NUL нельзя передать аргументом стока


def format_message(alerts: list[dict]) -> str:
    """Одна строка на набор тревог — единый аргумент команды стока."""
    parts = [f"[{_one_line(a['duty'])}] {a['kind']}: {_one_line(a['detail'])}" for a in alerts]
    return f"hw-run duties: тревог {len(parts)}: " + "; ".join(parts)


def _sink_selector(sink: dict) -> str:
    selector = sink["worktree"]
    kind, sep, value = selector.partition(":")
    if sep and kind == "path" and value.startswith("~"):  # реестр без абсолютных путей
        selector = "path:" + os.path.expanduser(value)
    return selector


def _read_card_comment(selector: str, timeout_s: float = SINK_TIMEOUT_S) -> tuple[str | None, str]:
    """Прочитать комментарий карточки: (текст, "") либо (None, причина). Любая
    неудача — код ≠ 0, таймаут, OSError, не JSON, нет строки result.worktree.comment —
    отменяет отправку."""
    try:
        proc = subprocess.run(["orca", "worktree", "show", "--worktree", selector, "--json"],
                              capture_output=True, stdin=subprocess.DEVNULL,
                              timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"orca worktree show не выполнен: {exc.__class__.__name__}"
    if proc.returncode != 0:
        return None, f"orca worktree show вернул код {proc.returncode}"
    try:
        data = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "orca worktree show отдал не JSON"
    node = data.get("result") if isinstance(data, dict) else None
    node = node.get("worktree") if isinstance(node, dict) else None
    comment = node.get("comment") if isinstance(node, dict) else None
    if not isinstance(comment, str):
        return None, "в ответе show нет строки result.worktree.comment"
    return comment, ""


def merge_comment(message: str, old: str) -> str:
    """Новый текст сверху, прежний ниже. Если оба вместе с пустой строкой
    между ними помещаются в лимит Orca, они возвращаются целиком, без пометки.
    Если нет и под новым остаётся место хотя бы для одного знака старого
    текста, режется только СТАРЫЙ текст (хвост,
    с «…»), новый идёт целиком. Иначе (новый текст у самого лимита Orca или
    длиннее) старый выпадает целиком, а хвост нового уступает место пометке
    «…обрезано», так что у лимита новый текст может потерять несколько
    последних знаков (ревью #809, круг 5: карточка не теряет пакет тревог
    сторожа из-за ночных строк поверх него)."""
    full = message + "\n\n" + old if old else message
    if len(full) <= CARD_COMMENT_MAX:
        return full
    # Что-то выпадает — результат всегда несёт видимую пометку (круг 6).
    room = CARD_COMMENT_MAX - len(message) - 2 - 1  # "\n\n" и «…» старого хвоста
    if old and room >= 1:
        return message + "\n\n" + old[:room] + "…"
    # старому тексту места нет (или новый сам длиннее лимита): хвост нового
    # уступает место пометке, прежний текст целиком выпадает под ней
    return message[:CARD_COMMENT_MAX - len(CLIP_MARK)] + CLIP_MARK


def sink_argv(registry: dict, sink_cmd: str | None, message: str,
              timeout_s: float = SINK_TIMEOUT_S) -> list[str]:
    """Аргументы стока: --sink-cmd сильнее sink.cmd реестра, тот сильнее умолчания orca.
    Умолчание перед отправкой читает прежний комментарий карточки и ставит тревогу
    поверх него; нечитаемая карточка — SinkUnreadable, тревога не отправляется."""
    if sink_cmd:
        base = shlex.split(sink_cmd)
        if not base:
            raise DutiesError("--sink-cmd: пустая команда")
        return base + [message]
    sink = registry["sink"]
    if sink.get("cmd"):
        return list(sink["cmd"]) + [message]
    selector = _sink_selector(sink)
    old, reason = _read_card_comment(selector, timeout_s)
    if old is None:
        raise SinkUnreadable(reason)
    return ["orca", "worktree", "set", "--worktree", selector,
            "--comment", merge_comment(message, old), "--unread"]


def _send(argv: list[str], timeout_s: float = SINK_TIMEOUT_S) -> bool:
    """Сток наследует stdout/stderr (сообщение видно вызывающему); код 0 = доставлено."""
    try:
        proc = subprocess.run([str(a) for a in argv], timeout=timeout_s,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def sink_lock_path() -> Path:
    """Замок стока: один на всех писателей комментария карточки. Домашний
    каталог — из passwd, не из окружения: таймер и оболочка видят один файл."""
    home = pwd.getpwuid(os.getuid()).pw_dir
    return Path(home) / ".local" / "state" / "hw-run" / "duties" / "sink.lock"


def _acquire_sink_lock(lock_deadline: float) -> tuple[int | None, str | None]:
    """flock на sink.lock до абсолютного срока lock_deadline (time.monotonic):
    (fd, None) либо (None, причина). Открытие O_RDWR|O_CREAT с O_NOFOLLOW
    (симлинк на чужой файл — отказ) и O_NONBLOCK (FIFO под именем замка не
    подвешивает открытие); регулярность проверяется по fstat до flock — отказ
    fstat закрывает fd и возвращает отказ замка, а не исключение наружу.
    Срок — абсолютный срок вызывающего: сверяется до первой попытки flock и
    после каждого сна, сон не длиннее остатка; медленные mkdir/open/fstat
    не продлевают ожидание за исходный рубеж (ревью job-20261229T190024-40428f,
    п.3). Каталог создаётся 0700. sink_lock_path() внутри try: KeyError
    (нет записи passwd) и OSError — отказ захвата замка, а не исключение
    наружу: тревога остаётся в pending (ревью #809, круг 5)."""
    start = time.monotonic()
    try:
        path = sink_lock_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC
                     | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except (OSError, KeyError) as exc:
        return None, f"замок стока не открыт: {type(exc).__name__}"
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None, "замок стока не прочитан: fstat"
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        return None, "замок стока не обычный файл"
    wait_s = max(lock_deadline - start, 0.0)
    while True:
        if time.monotonic() >= lock_deadline:
            os.close(fd)
            return None, (f"замок стока не освобождён за {wait_s:g} с")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd, None
        except OSError:
            rem = lock_deadline - time.monotonic()
            if rem <= 0:
                os.close(fd)
                return None, (f"замок стока не освобождён за {wait_s:g} с")
            time.sleep(min(0.05, rem))


def deliver_sink(registry: dict, sink_cmd: str | None, message: str,
                 timeout_s: float = SINK_TIMEOUT_S,
                 deadline: float | None = None) -> bool:
    """Доставка одного сообщения в сток. cmd-стоки — один вызов команды;
    умолчание orca — show → merge → set под общим замком sink.lock: сторож
    дел и утренняя строка итога ночи не затирают комментарий друг друга.
    deadline — абсолютный срок программы (time.monotonic): перед ожиданием
    замка, show и set остаток пересчитывается до него, истёк — отказ до
    вызовов; без deadline (сторож дел) — прежние таймауты. False — сток
    отказал (включая нечитаемую карточку и не взятый замок);
    SinkUnreadable поднимается наверх для своего сообщения вызывающего."""

    def capped() -> float | None:
        if deadline is None:
            return None
        return max(deadline - time.monotonic(), 0.0)

    left = capped()
    if left is not None and left <= 0:
        print("сток: срок программы истёк", file=sys.stderr)
        return False
    if sink_cmd or registry["sink"].get("cmd"):
        step = timeout_s if left is None else min(timeout_s, left)
        return _send(sink_argv(registry, sink_cmd, message, timeout_s=step),
                     timeout_s=step)
    # Круг 4 (ревью job-20261229T190024-40428f, п.3): в замок уходит абсолютный
    # срок вызывающего (ограничен SINK_LOCK_TIMEOUT_S от старта), а не остаток
    # на момент вызова: медленные mkdir/open/fstat не продлевают ожидание за
    # исходный рубеж.
    start_monotonic = time.monotonic()
    lock_deadline = start_monotonic + SINK_LOCK_TIMEOUT_S
    if deadline is not None:
        lock_deadline = min(lock_deadline, deadline)
    lock_fd, reason = _acquire_sink_lock(lock_deadline)
    if lock_fd is None:
        print(f"сток: {reason}", file=sys.stderr)
        return False
    try:
        # критический участок: show → merge → set одним замком, вторая
        # рука ждёт и читает уже обновлённый комментарий; перед каждым
        # шагом остаток до срока программы пересчитывается
        left = capped()
        if left is not None and left <= 0:
            print("сток: срок программы истёк", file=sys.stderr)
            return False
        step = timeout_s if left is None else min(timeout_s, left)
        argv = sink_argv(registry, None, message, timeout_s=step)
        left = capped()
        if left is not None and left <= 0:
            print("сток: срок программы истёк", file=sys.stderr)
            return False
        return _send(argv, timeout_s=timeout_s if left is None
                     else min(timeout_s, left))
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _report_lines(alerts: list[dict]) -> list[str]:
    """Человеческий отчёт в stderr: stdout оставлен выводу стока."""
    if not alerts:
        return ["hw-run duties check: тревог нет"]
    lines = [f"hw-run duties check: тревог {len(alerts)}"]
    lines += [f"- [{a['duty']}] {a['kind']}: {a['detail']}" for a in alerts]
    return lines


def _prune_alert_state(data: dict, now: float) -> dict:
    """История отправок живёт не дольше SENT_TTL_S. Отложенные тревоги по сроку не
    удаляются: уходят только доставкой (Codex PR #628 — иначе неделя отказов стока
    молча съедала тревогу уже решённого сбоя)."""
    sent = {key: ts for key, ts in (data.get("sent") or {}).items()
            if isinstance(ts, (int, float)) and now - ts < SENT_TTL_S}
    pending = {key: alert for key, alert in (data.get("pending") or {}).items()
               if isinstance(alert, dict)}
    return {"sent": sent, "pending": pending}


def cmd_check(registry_path=None, state_dir=None, sink_cmd: str | None = None,
              now: float | None = None) -> None:
    """Сторож: печать тревог в stderr и доставка новых в сток (None: stdout — для стока)."""
    registry = load_registry(registry_path)
    directory = Path(state_dir or default_state_dir())
    now = _now() if now is None else now

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_fd = os.open(directory / "alerts.lock", os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        # факт читается под замком: параллельная проверка со старым снимком не сбросит
        # ключ, который соседняя уже отправила (иначе тот же сбой ушёл бы дважды)
        state = load_state(directory)
        alerts = check(registry, state, now)
        for line in _report_lines(alerts):
            print(line, file=sys.stderr)
        data, warning = _read_json(directory / ALERTS_FILE)
        if warning:
            print(warning, file=sys.stderr)
        pruned = _prune_alert_state(data or {}, now)
        sent, pending = pruned["sent"], pruned["pending"]
        # тревога, которой больше нет в факте, снова взводится: повтор после починки дойдёт;
        # отложенное с уже исправленным условием утром не доставляется (review184: из
        # pending выбрасываются ключи, которых нет в текущих тревогах)
        current = {a["key"] for a in alerts}
        # дело с нечитаемым состоянием: факт неизвестен, а не исправлен — его прежние
        # отметки sent/pending сохраняются, иначе после восстановления чтения та же
        # неисправность ушла бы повторно (заметка ревью #837)
        unknown = {name for name, st in state.items() if isinstance(st, dict) and st.get(UNREADABLE_KEY)}
        # состояние потеряно, а новая проверка ещё не удалась: прежняя находка не снята
        no_finding = {duty["name"] for duty in registry["duties"] if duty.get("findings")
                      and "last_finding" not in (state.get(duty["name"]) or {})}

        def state_bound(key: str) -> bool:
            """Ключ overdue/failed дела, чьё состояние не прочитано: только они зависят от
            состояния; over_limit и consumer_missing проверяются независимо от него."""
            name, _, kind = key.partition(":")
            kind = kind.partition(":")[0]
            return (name in unknown and kind in STATE_BOUND_KINDS) or (name in no_finding and kind == "found")

        def kept(key: str) -> bool:
            return key in current or state_bound(key)

        sent = {key: ts for key, ts in sent.items() if kept(key)}
        pending = {key: alert for key, alert in pending.items() if kept(key)}

        new = [a for a in alerts if a["key"] not in sent]
        prod_new = [a for a in new if a["prod"]]
        plain_new = [a for a in new if not a["prod"]]
        window = in_night_window(now)
        delivery: list[dict] = []
        flush = False
        if prod_new:  # прод будит сразу в любое время
            delivery += prod_new
        if plain_new:
            if window:
                for alert in plain_new:
                    pending.setdefault(alert["key"], {**alert, "held_at": now})
                print(f"ночное окно: {len(plain_new)} новых тревог отложены до утра", file=sys.stderr)
            else:
                delivery += plain_new
                flush = True
        elif not window and pending:
            flush = True
        if flush:  # утренняя доставка: отложенное плюс новое одним сообщением
            # неподтверждённые (состояние дела не прочитано) ждут в pending восстановления чтения
            held = {k: a for k, a in pending.items()
                    if all(a["key"] != d["key"] for d in delivery) and not state_bound(k)}
            delivery += list(held.values())
        if delivery:
            delivered, card_refused = False, None
            try:
                delivered = deliver_sink(registry, sink_cmd,
                                         format_message(delivery))
            except SinkUnreadable as unreadable:
                card_refused = str(unreadable)
                print(f"сток: прежний комментарий карточки не прочитан ({unreadable}); "
                      f"тревога остаётся в pending", file=sys.stderr)
            if delivered:
                for alert in delivery:
                    sent[alert["key"]] = now
                    pending.pop(alert["key"], None)
                print(f"сток: отправлено {len(delivery)} тревог одним сообщением", file=sys.stderr)
            else:
                if card_refused is None:
                    print("сток не принят тревогу: повтор следующим check", file=sys.stderr)
                for alert in delivery:
                    pending.setdefault(alert["key"], {**alert, "held_at": now})
        _write_json(directory / ALERTS_FILE, {"pending": pending, "sent": sent})
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)
    if delivery and any(alert["key"] in pending for alert in delivery):
        # Молчание не успех: недоставленная тревога даёт ненулевой код (дело реестра — неуспех).
        raise DutiesError(f"сток не принял {len(delivery)} тревог; они в pending, повтор следующим check")


def cmd_run(registry_path=None, state_dir=None, now: float | None = None, *,
            skip: frozenset[str] = frozenset()) -> dict:
    """Выполнить созревшие дела и записать состояние; сводка — возвращается вызывающему."""
    registry = load_registry(registry_path)
    directory = Path(state_dir or default_state_dir())
    state = load_state(directory)
    return run_due(registry, state, _now() if now is None else now, state_dir=directory, skip=skip)
