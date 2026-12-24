"""Денежный журнал платного API OpenAI программы hermes (issue #1124).

Один блок `hermes:` в roster.yaml держит всю настройку: адрес ключа hw-secrets, потолок за
календарный месяц UTC, предел ходов, окно, цены ($ за 1 млн токенов) и предел одного
задания (job_cap_usd). Имён моделей в коде нет.

Расход задания читается из state.db его собственной папки HERMES_HOME: Hermes пишет туда
токены каждого учтённого запроса, и главных, и побочных. По ней hw-run во время работы
останавливает задание на job_cap_usd (over_job_cap), по ней же закрывает бронь. Запросы, которых
в базе ещё или вовсе нет (идущий в момент остановки, прощальные на пределе ходов),
покрывает запас margin_usd. Бронь = предел задания + запас. База не читается — списывается
вся бронь; Hermes не запускался вовсе (hw_run._marked_start) — бронь возвращается; нет цены или повреждён журнал — отказ до запуска. Каждая запись несёт сумму своих
полей и предыдущей записи (link): правка, пропажа и перестановка строк видны, кроме пропажи
последних строк целиком. Расход того же бонуса вне
hw-run журнал не видит: общий предел держит кабинет OpenAI.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

ONE_MILLION = Decimal(1_000_000)
PRICE_KEYS = ("input", "cached_input", "cache_write", "output")
WARN_SHARES = (Decimal("0.50"), Decimal("0.80"))
RESERVE, SETTLE = "reserve", "settle"
AMOUNT_RE = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,12})?\Z")  # как пишет _plain; без степеней и знаков
MONTH_RE = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])\Z")
JOB_RE = re.compile(r"job-[A-Za-z0-9-]{1,80}\Z")
MODEL_RE = re.compile(r"[A-Za-z0-9._/-]{1,96}\Z")
KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
FOLDER_RE = re.compile(r"/[A-Za-z0-9._/-]{0,120}\Z")
ROTATE_BYTES = 1024 * 1024  # больше — закрытые прошлые месяцы уходят в архив рядом
STORE_NAME = "state.db"  # база сессий Hermes в HERMES_HOME задания
# Самый быстрый мыслимый расход, пока база молчит: каждые 5 с запрос на всё окно мимо кэша и
# 4000 токенов ответа. Реальный Hermes медленнее (проба 23.12: 4 запроса за 8 с по 10-15 тыс.).
BLIND_REQUEST_S, BLIND_OUTPUT = 5, 4000
MAX_COUNT = 10**9  # больше токенов за задание не бывает: такая база испорчена, списать всю бронь
UNCOUNTED_REQUESTS = 2  # проба 23.12: на пределе ходов Hermes шлёт до двух запросов мимо базы


class SpendError(Exception):
    """Отказ с понятной причиной; значения секретов и путей не повторяются."""


def _money(value: Decimal) -> str:
    """Деньги для показа: до 6 знаков, без хвостовых нулей, минимум два знака."""
    text = f"{value.quantize(Decimal('0.000001')):.6f}".rstrip("0")
    if "." not in text:
        return text + ".00"
    whole, frac = text.split(".", 1)
    return whole + "." + (frac + "00")[:2] if len(frac) < 2 else text


def journal_path() -> Path:
    """hermes-spend.jsonl рядом с scores.jsonl: env читается в момент вызова."""
    base = os.environ.get("XDG_STATE_HOME") or Path(os.environ.get("HOME") or Path.home()) / ".local" / "state"
    return Path(base) / "hw-run" / "hermes-spend.jsonl"


def month(now: dt.datetime | None = None) -> str:
    """Календарный месяц UTC вида 2026-12 (смена месяца обнуляет счёт)."""
    when = now if now is not None else dt.datetime.now(dt.timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return f"{when.year:04d}-{when.month:02d}"


def _roster_path() -> Path:
    import hw_run  # лениво: hw_run зовёт этот модуль, обратного импорта на верхнем уровне нет

    return Path(os.environ.get("HW_RUN_ROSTER", hw_run.DEFAULT_ROSTER))


def _positive_int(block: dict, key: str, what: str) -> int:
    value = block.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SpendError(f"hermes.spend.{key} должен быть положительным целым ({what})")
    return value


def _price(value) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise SpendError("hermes.spend.prices: цена должна быть числом") from None
    if not amount.is_finite() or amount < 0:
        raise SpendError("hermes.spend.prices: цена должна быть конечной и не отрицательной")
    return amount


def settings(path: str | Path | None = None) -> dict:
    """Блок hermes: из roster.yaml, проверенный по форме. Единственное место настройки
    программы (issue #1124): адрес ключа, потолок месяца, пределы задания, цены."""
    try:
        data = yaml.safe_load(Path(path if path is not None else _roster_path()).read_text(encoding="utf-8"))
    except OSError as exc:
        raise SpendError(f"roster не читается: {exc.__class__.__name__}") from None
    except (yaml.YAMLError, UnicodeDecodeError):
        raise SpendError("roster не разбирается") from None
    block = (data or {}).get("hermes") if isinstance(data, dict) else None
    if not isinstance(block, dict):
        raise SpendError("roster: нет блока hermes (адрес ключа, потолок, цены)")
    secrets = block.get("secrets")
    if not isinstance(secrets, dict) or not all(
            isinstance(secrets.get(key), str) and secrets.get(key)
            for key in ("project", "env", "key")):
        raise SpendError("hermes.secrets: нужны project, env, paths, key (адрес ключа hw-secrets)")
    paths = secrets.get("paths")
    if (not isinstance(paths, list) or not paths or len(set(map(str, paths))) != len(paths)
            or not all(isinstance(path, str) and FOLDER_RE.fullmatch(path) for path in paths)):
        raise SpendError("hermes.secrets.paths: нужен список разных папок ключей по порядку")
    if (not KEY_RE.fullmatch(secrets["key"])
            or not MODEL_RE.fullmatch(secrets["project"]) or not MODEL_RE.fullmatch(secrets["env"])):
        raise SpendError("hermes.secrets: недопустимые символы в адресе ключа")
    spend = block.get("spend")
    if not isinstance(spend, dict):
        raise SpendError("hermes.spend: нужен словарь (потолок, пределы, цены)")
    cap = _price(spend.get("cap_usd_per_month"))
    if cap <= 0:
        raise SpendError("hermes.spend.cap_usd_per_month должен быть больше нуля")
    limits = {
        "max_turns": _positive_int(spend, "max_turns", "предел ходов задания"),
        "window_tokens": _positive_int(spend, "window_tokens", "предел окна задания"),
    }
    prices_block = spend.get("prices")
    if not isinstance(prices_block, dict) or not prices_block:
        raise SpendError("hermes.spend.prices: нужен словарь «модель: цены»")
    prices: dict[str, dict[str, Decimal]] = {}
    for model, row in prices_block.items():
        if not isinstance(model, str) or not MODEL_RE.fullmatch(model) or not isinstance(row, dict):
            raise SpendError("hermes.spend.prices: запись должна быть «модель: цены»")
        row_prices = {key: _price(row.get(key)) for key in PRICE_KEYS}
        if any(value == 0 for value in row_prices.values()):
            raise SpendError("hermes.spend.prices: нулевая цена не является верхней границей")
        job_cap = _price(row.get("job_cap_usd"))
        if job_cap <= UNCOUNTED_REQUESTS * limits["window_tokens"] * max(row_prices.values()) / ONE_MILLION:
            raise SpendError("hermes.spend.prices: job_cap_usd должен быть больше запаса на два полных окна")
        prices[model] = {**row_prices, "job_cap": job_cap}
    return {"secrets": dict(secrets), "cap": cap, "limits": limits, "prices": prices}


def _row(model_id: str, conf: dict) -> dict:
    row = conf["prices"].get(model_id)
    if row is None:
        raise SpendError(f"нет цены модели {model_id} в hermes.spend.prices: бронь не считается, запуск отказан")
    return row


def margin_usd(model_id: str, conf: dict) -> Decimal:
    """Запас на запросы мимо базы: каждый — не больше окна токенов по самой дорогой цене."""
    row = _row(model_id, conf)
    dearest = max(row[key] for key in PRICE_KEYS)
    return UNCOUNTED_REQUESTS * Decimal(conf["limits"]["window_tokens"]) * dearest / ONE_MILLION


def reservation_usd(model_id: str, conf: dict) -> Decimal:
    """Бронь задания: предел, на котором его останавливает надзор, плюс запас."""
    return (_row(model_id, conf)["job_cap"] + margin_usd(model_id, conf)).quantize(Decimal("0.000001"))


def blind_seconds(model_id: str, conf: dict) -> int:
    """Сколько секунд расход вслепую заведомо умещается в предел задания: база может ожить в самом
    конце, и final_cost прибавит к увиденному запас — предел с запасом и есть бронь."""
    row = _row(model_id, conf)
    request = (conf["limits"]["window_tokens"] * max(row["input"], row["cached_input"], row["cache_write"])
               + BLIND_OUTPUT * row["output"]) / ONE_MILLION
    return int(row["job_cap"] // request) * BLIND_REQUEST_S


def _price_row(model: str, conf: dict) -> dict:
    """Цены строки базы: точное имя, датированный снимок настроенной модели или, для
    незнакомой модели, самая дорогая цена каждого вида."""
    prices = conf["prices"]
    if model in prices:
        return prices[model]
    # только дата: gpt-X-pro — другая модель, её цена не цена gpt-X
    known = [name for name in prices if re.fullmatch(re.escape(name) + r"-[0-9][0-9-]*", model)]
    if known:
        return prices[max(known, key=len)]
    return {key: max(row[key] for row in prices.values()) for key in PRICE_KEYS}


def store_usage(home: Path, conf: dict) -> dict | None:
    """Расход задания из state.db: {"usd", "calls", "model", "session_id"} или None, когда базы
    нет, она не читается или пуста. calls, model и session_id — главного цикла."""
    path = home / STORE_NAME
    if path.is_symlink() or not path.is_file():
        return None
    try:
        with contextlib.closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute(
                "SELECT session_id, model, task, api_call_count, input_tokens, cache_read_tokens,"
                " cache_write_tokens, output_tokens FROM session_model_usage ORDER BY first_seen").fetchall()
    except sqlite3.Error:
        return None
    if not rows:
        return None
    total, calls, main = Decimal("0"), 0, None
    for session_id, model, task, count, *tokens in rows:
        if not isinstance(model, str) or any(
                not isinstance(n, int) or not 0 <= n <= MAX_COUNT for n in (count, *tokens)):
            return None
        row = _price_row(model, conf)
        # порядок PRICE_KEYS совпадает с порядком столбцов; reasoning входит в output
        total += sum((n * row[key] for n, key in zip(tokens, PRICE_KEYS, strict=True)), Decimal("0"))
        if not task:
            calls += count
            main = main or (model, session_id)
    return {"usd": (total / ONE_MILLION).quantize(Decimal("0.000001")), "calls": calls,
            "model": main[0] if main else None, "session_id": main[1] if main else None}


def over_job_cap(model_id: str, usage: dict, conf: dict) -> bool:
    """Пора останавливать: до предела задания остался запас. За шаг надзора Hermes успевает ещё
    запрос-другой, а final_cost прибавит запас мимо базы — вместе это не больше брони."""
    return usage["usd"] >= _row(model_id, conf)["job_cap"] - margin_usd(model_id, conf)


def final_cost(model_id: str, usage: dict | None, conf: dict, *, clean: bool) -> Decimal | None:
    """Сумма итога: расход из базы; при остановке, сбое или пределе ходов — плюс запас.
    None — базы нет, списать всю бронь."""
    if usage is None:
        return None
    if clean and usage["calls"] < conf["limits"]["max_turns"]:
        return usage["usd"]
    return usage["usd"] + margin_usd(model_id, conf)


def _amount(value, number: int) -> Decimal:
    if not isinstance(value, str) or not AMOUNT_RE.fullmatch(value):
        raise SpendError(f"журнал расхода повреждён: строка {number}: сумма")
    return Decimal(value)


def _plain(value: Decimal) -> str:
    return f"{value:f}"


def _link(previous: str, record: dict) -> str:
    """Сумма записи вместе с суммой предыдущей: от случайной порчи, не от подделки."""
    body = json.dumps({key: value for key, value in record.items() if key != "link"}, sort_keys=True)
    return hashlib.sha256((previous + body).encode()).hexdigest()


def _record(line: str, number: int, previous: str) -> dict:
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        raise SpendError(f"журнал расхода повреждён: строка {number} не разбирается") from None
    if not isinstance(record, dict):
        raise SpendError(f"журнал расхода повреждён: строка {number} не словарь")
    if record.get("link") != _link(previous, record):
        raise SpendError(f"журнал расхода повреждён: строка {number}: контрольная сумма")
    event = record.get("event")
    if event not in (RESERVE, SETTLE):
        raise SpendError(f"журнал расхода повреждён: строка {number}: неизвестное событие")
    if (not isinstance(record.get("ts"), (int, float)) or isinstance(record.get("ts"), bool)
            or not isinstance(record.get("month"), str) or not MONTH_RE.fullmatch(record["month"])
            or not isinstance(record.get("job_id"), str) or not JOB_RE.fullmatch(record["job_id"])):
        raise SpendError(f"журнал расхода повреждён: строка {number}: поля записи")
    try:  # месяц записи нужен счёту: время обязано быть настоящей датой
        month(dt.datetime.fromtimestamp(record["ts"], dt.timezone.utc))
    except (OSError, OverflowError, ValueError):
        raise SpendError(f"журнал расхода повреждён: строка {number}: время") from None
    record["usd"] = _amount(record.get("usd"), number)
    if event == RESERVE:
        if not isinstance(record.get("model"), str) or not MODEL_RE.fullmatch(record["model"]):
            raise SpendError(f"журнал расхода повреждён: строка {number}: модель")
        if not record["usd"]:  # бронь без денег пропустила бы лишнее задание
            raise SpendError(f"журнал расхода повреждён: строка {number}: сумма брони")
    else:
        record["reserved"] = _amount(record.get("reserved"), number)
    return record


def _read_journal(handle) -> list[dict]:
    """Журнал любого размера: предел запер бы запуск, итог и собственную уборку (_rotate)."""
    handle.seek(0)
    try:
        raw = handle.read()
    except (OSError, UnicodeDecodeError):
        raise SpendError("журнал расхода не читается: отказ до запуска") from None
    if raw and not raw.endswith("\n"):  # оборванная запись склеилась бы со следующей
        raise SpendError("журнал расхода повреждён: последняя запись оборвана")
    records = []
    opened: dict[str, dict] = {}
    for number, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        record = _record(line, number, records[-1]["link"] if records else "")
        # Строгие пары «бронь — итог»: затёртая бронь или чужой итог вернули бы деньги, которых
        # никто не считал. admission закрывает прежнюю бронь задания до новой.
        reserve = opened.pop(record["job_id"], None)
        if record["event"] == RESERVE:
            if reserve is not None:
                raise SpendError(f"журнал расхода повреждён: строка {number}: вторая бронь задания без итога")
            opened[record["job_id"]] = record
        elif reserve is None or record["month"] != reserve["month"] or record["reserved"] != reserve["usd"]:
            raise SpendError(f"журнал расхода повреждён: строка {number}: итог не сходится с бронью")
        records.append(record)
    return records


def _open_locked():
    """Журнал под замком файла: чтение и запись — одна критическая секция. Пока ждали замок, файл
    мог смениться архивированием (_rotate) — тогда открыть новый."""
    path = journal_path()
    for _ in range(5):
        handle = _lock_file(path)
        with contextlib.suppress(FileNotFoundError):
            if os.path.samestat(os.fstat(handle.fileno()), os.stat(path, follow_symlinks=False)):
                return handle
        handle.close()
    raise SpendError("журнал расхода занят: отказ до запуска")


def _lock_file(path: Path):
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise SpendError(f"журнал расхода не открывается: {exc.__class__.__name__}") from None
    try:
        deadline = time.monotonic() + 5.0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise SpendError("журнал расхода занят: отказ до запуска") from None
                time.sleep(0.1)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SpendError("журнал расхода не обычный файл")
        if st.st_nlink > 1:  # 0 — файл сменило архивирование, это решает _open_locked
            raise SpendError("журнал расхода не единственный жёсткой ссылкой")
        handle = os.fdopen(fd, "r+", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    return handle


def _totals(records: list[dict], month_key: str) -> dict:
    """Месяц: потрачено, идёт (все незакрытые брони, и прошлого месяца), заданий. Задание на стыке
    месяцев входит в оба целиком: когда именно ушли деньги, журнал не знает, а потолок
    не должен занизить ни один месяц. Итог «из будущего» (часы сервера прыгали) тоже считается."""
    this_month = [record for record in records if record["month"] == month_key]
    spent = sum((record["usd"] for record in records if record["event"] == SETTLE and month_key <= max(
        record["month"], month(dt.datetime.fromtimestamp(record["ts"], dt.timezone.utc)))), Decimal("0"))
    running = sum((record["usd"] for record in _open_reserves(records).values()), Decimal("0"))
    jobs = {record["job_id"] for record in this_month if record["event"] == RESERVE}
    return {"spent": spent, "running": running, "committed": spent + running, "jobs": len(jobs)}


def _open_reserves(records: list[dict]) -> dict[str, dict]:
    """Последняя незакрытая бронь каждого задания (порядок журнала решает пару бронь-итог)."""
    open_reserves: dict[str, dict] = {}
    for record in records:
        if record["event"] == RESERVE:
            open_reserves[record["job_id"]] = record
        else:
            open_reserves.pop(record["job_id"], None)
    return open_reserves


def _append(handle, records: list[dict], record: dict) -> None:
    """Запись целиком или никак: сорвалась (место, диск) — журнал обрезается до прежней длины."""
    previous = records[-1]["link"] if records else ""
    line = json.dumps({**record, "link": _link(previous, record)}, ensure_ascii=False)
    checked = _record(line, len(records) + 1, previous)  # не записать то, что сами же не прочтём
    fd = handle.fileno()
    end = os.lseek(fd, 0, os.SEEK_END)
    data = (line + "\n").encode()
    try:
        while data:
            data = data[os.write(fd, data):]
        os.fsync(fd)
    except OSError as exc:
        os.ftruncate(fd, end)
        raise SpendError(f"журнал расхода не пишется: {exc.__class__.__name__}") from None
    records.append(checked)


def _rotate(month_key: str) -> None:
    """Большой журнал: пары прошлых месяцев — в архив рядом, незакрытые брони и всё, что касается
    этого месяца, остаются с новыми суммами. Сбой диска журнал не меняет: повтор в другой раз."""
    path = journal_path()
    with _open_locked() as handle:
        if os.fstat(handle.fileno()).st_size <= ROTATE_BYTES:
            return
        records = _read_journal(handle)
        old: set[int] = set()
        opened: dict[str, int] = {}
        for index, record in enumerate(records):
            if record["event"] == RESERVE:
                opened[record["job_id"]] = index
                continue
            first = opened.pop(record["job_id"])
            if max(record["month"], month(dt.datetime.fromtimestamp(record["ts"], dt.timezone.utc))) < month_key:
                old |= {first, index}
        if not old:
            return
        lines, link = [], ""
        for index, record in enumerate(records):
            if index not in old:
                raw = {key: _plain(value) if isinstance(value, Decimal) else value for key, value in record.items()}
                link = raw["link"] = _link(link, raw)
                lines.append(json.dumps(raw, ensure_ascii=False) + "\n")
        handle.seek(0)
        stamp = time.time_ns()
        archive, fresh = (path.with_name(f"{path.stem}.{kind}-{stamp}.jsonl") for kind in ("archive", "new"))
        try:
            for target, text in ((archive, handle.read()), (fresh, "".join(lines))):
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    out.write(text)
                    out.flush()
                    os.fsync(out.fileno())
            os.replace(fresh, path)
        except OSError:
            for target in (archive, fresh):
                with contextlib.suppress(OSError):
                    target.unlink()


def _over_cap(conf: dict, totals: dict, reservation: Decimal) -> str:
    return (f"потолок месяца {conf['cap']} $: потрачено {totals['spent']} $ "
            f"+ брони идущих {totals['running']} $ + бронь {reservation} $ не помещается")


def would_refuse(model_id: str, conf: dict, *, now: dt.datetime | None = None) -> str | None:
    """Причина, по которой бронь этого задания не помещается в месяц, или None.
    Чтение без записи: предфильтр замены (hw-run _fallback_plan); решающий гейт — admission."""
    month_key = month(now)
    try:
        reservation = reservation_usd(model_id, conf)
    except SpendError as exc:
        return str(exc)
    try:
        with _open_locked() as handle:
            records = _read_journal(handle)
    except SpendError as exc:
        return str(exc)
    totals = _totals(records, month_key)
    if totals["committed"] + reservation > conf["cap"]:
        return _over_cap(conf, totals, reservation)
    return None


def admission(model_id: str, job_id: str, *, conf: dict | None = None, now: dt.datetime | None = None,
              stale=None) -> dict:
    """Бронь до запуска под замком журнала: потрачено + брони идущих + бронь этого ≤ потолка,
    иначе SpendError (отказ и следующая замена). stale(бронь): None — чужую бронь
    держать, сумма — она осиротела. Осиротевшая и прежняя бронь этого же задания списываются
    полностью, а если израсходовано больше — по расходу."""
    conf = settings() if conf is None else conf
    month_key = month(now)
    reservation = reservation_usd(model_id, conf)
    _rotate(month_key)
    with _open_locked() as handle:
        records = _read_journal(handle)
        for open_job, reserve in list(_open_reserves(records).items()):
            floor = Decimal("0") if open_job == job_id else stale(reserve) if stale is not None else None
            if floor is None:
                continue
            charged = max(reserve["usd"], floor)
            settle_record = {"ts": now.timestamp() if now else time.time(), "month": reserve["month"], "job_id": open_job,
                             "event": SETTLE, "usd": _plain(charged),
                             "reserved": _plain(reserve["usd"])}
            _append(handle, records, settle_record)
        totals = _totals(records, month_key)
        if totals["committed"] + reservation > conf["cap"]:
            raise SpendError(_over_cap(conf, totals, reservation))
        _append(handle, records, {"ts": time.time(), "month": month_key, "job_id": job_id,
                                  "model": model_id, "event": RESERVE, "usd": _plain(reservation)})
    return {"month": month_key, "reserved": _money(reservation), "cap": _money(conf["cap"]),
            "spent": _money(totals["spent"]), "running": _money(totals["running"]),
            "committed": _money(totals["committed"] + reservation)}


def settle(job_id: str, actual: Decimal | None, *, floor: Decimal | None = None, now: dt.datetime | None = None) -> dict | None:
    """Итог задания: последняя незакрытая бронь заменяется фактом (actual) — разница
    факта и брони дописывается в месяц брони и в месяц списания (_totals). actual None (база расхода не читается)
    — списывается вся бронь. Брони у задания нет — итог не пишется."""
    with _open_locked() as handle:
        records = _read_journal(handle)
        reserve = _open_reserves(records).get(job_id)
        if reserve is None:
            return None
        charged = reserve["usd"] if actual is None else actual.quantize(Decimal("0.000001"))
        charged = max(charged, floor or Decimal("0"))  # не меньше того, что надзор уже видел
        record = {"ts": now.timestamp() if now else time.time(), "month": reserve["month"], "job_id": job_id,
                  "event": SETTLE, "usd": _plain(charged), "reserved": _plain(reserve["usd"])}
        _append(handle, records, record)
        return {**{key: str(value) for key, value in record.items() if key != "ts"}}


def release(job_id: str) -> dict | None:
    """Возврат брони: запуск не состоялся, расхода нет (итог с нулём)."""
    return settle(job_id, Decimal("0"))


def summary(*, now: dt.datetime | None = None) -> dict:
    """Месяц для показа: потолок, потрачено, идёт, заданий. Повреждённый журнал — SpendError."""
    conf = settings()
    month_key = month(now)
    with _open_locked() as handle:
        records = _read_journal(handle)
    totals = _totals(records, month_key)
    left = conf["cap"] - totals["committed"]
    share = (totals["committed"] / conf["cap"]) if conf["cap"] > 0 else Decimal("0")
    warning = 0
    for level in WARN_SHARES:
        if share >= level:
            warning = int(level * 100)
    return {"month": month_key, "cap": _money(conf["cap"]), "spent": _money(totals["spent"]),
            "running": _money(totals["running"]), "committed": _money(totals["committed"]),
            "left": _money(left), "jobs": totals["jobs"], "warning": warning}


def display_lines(*, now: dt.datetime | None = None) -> list[str]:
    """Строка `hw-run limits`: потрачено за месяц, осталось, заданий; ! при 50 и 80 %."""
    try:
        state = summary(now=now)
    except SpendError as exc:
        return [f"! hermes | openai-api | расход не показан: {exc}"]
    mark = "! " if state["warning"] else ""
    lines = [f"{mark}hermes | openai-api | потрачено {state['spent']} из {state['cap']} $ "
             f"(месяц {state['month']} UTC), брони {state['running']} $, осталось {state['left']} $, заданий {state['jobs']}"]
    if state["warning"]:
        lines[0] += f" — {state['warning']} % потолка"
    return lines
