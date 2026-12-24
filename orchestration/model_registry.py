#!/usr/bin/env python3
"""Канонический реестр моделей: models.yaml в корне репозитория.

Один загрузчик на hw-run, dispatch и шимы потребителей. Имён моделей в коде нет: они живут
только в данных. Схема записи (ключ — точный id модели):

    <id>:
      runtimes: [codex, pi]        # где модель запускается
      min_version: 6               # необязательно
      status: enabled|disabled     # по умолчанию enabled
      disabled_reason: "..."       # обязателен при disabled
      auto_pick: false             # по умолчанию true; false — только явный запрос
      roles: [..]                  # необязательно

Интерфейс: registry_path(), find(), status(), runtimes(), check() -> ModelRefused,
family_of_model(id) -> семейства модели (тот же разворот рецептов, что объявляет id; uses семейства
приносит семейства моделей, которыми оно пишет код).
CLI: --list | --add ID --runtimes a,b [--min-version N] [--role R] | --enable ID |
--disable ID --reason TXT | --check ID [--runtime R] (отказ — код 2 и текст).

Рецепт семейства (family_block) для программы без суффикса скорости берёт самую новую версию,
которую программа показывает в каталоге и которая прошла пробу (обзор моделей,
models_discovered.json; раздел «Обзор моделей» ниже). Нет обзора, он старше семи суток или
платный маршрут — рецепт такой, как в models.yaml. Каждый подъём версии пишется записью в
promotions.jsonl рядом с обзором; откаченная проверкой версия не поднимается, а без записи
в журнале не поднимается вовсе — умолчание остаётся рецептом, пока запись не появится
(запись раньше состояния, PR-4a круг 2: обзор, приехавший без журнала — обновление с
базового коммита, — умолчанием не становится). confirmed_only (рискованное ревью) не
поднимает никакой версии — только рецепт models.yaml (PR-4a; подтверждённые подъёмы для
рискованного ревью — следующий PR).
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import copy
import fcntl
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import yaml

STATUSES = ("enabled", "disabled")
_PLAIN_ID = re.compile(r"[A-Za-z][A-Za-z0-9._/+-]*")
_FIELD_ORDER = ("runtimes", "min_version", "status", "disabled_reason", "auto_pick", "roles", "cost")
_MASK = "(значение не показано)"
# split on purpose: the repository secret scan must not see a token prefix as a literal
_SECRET_PREFIXES = (("sk" + "-", "sk" + "_", "gh" + "p_", "gh" + "o_", "gh" + "u_", "gh" + "s_", "gh" + "r_",
                     "github_" + "pat_", "gl" + "pat-", "xo" + "x", "aki" + "a", "ey" + "j", "hf" + "_"))

# --- id каталога, версия модели и безопасное чтение JSON -----------------------------------------
# Перенесено из tools/hw-run/models_stale.py: одно разложение id на линейку и версию — для отчёта
# об устаревании и для обзора моделей; вторая копия правила разошлась бы с первой.

# id модели в каталоге программы: с префиксом провайдера (у pi) или без него.
CATALOG_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+:-]*")
MODEL_ID_MAX_CHARS = 128
LINE_MARK = "\u00a7"
# Хвостовые признаки скорости и усилия снимаются с конца id до поиска версии.
SPEED_EFFORT_TAILS = frozenset(
    {"fast", "ultrafast", "flex", "low", "medium", "high", "xhigh", "max", "none"})
# Версия — единственная часть вида v?ЦИФРЫ(.ЦИФРЫ)*; линейка помечается не-id-символом.
VERSION_PART = re.compile(r"v?[0-9]+(?:\.[0-9]+)*\Z")
BOUNDED_VERSION = re.compile(r"v?[0-9]{1,9}(?:\.[0-9]{1,9}){0,5}\Z")


def _read_regular(path, limit: int) -> bytes:
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=opener) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("invalid file type or size")
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("file grew past size limit")
    return raw


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate_json_key")
    return data


def _read_json(path, limit: int):
    return json.loads(_read_regular(path, limit), object_pairs_hook=_unique_object)


def version_key(text: str) -> tuple[int, ...]:
    """Версии сравниваются числами: 6 < 6.1 < 6.10; 6 и 6.0 равны (нули с конца не значат)."""
    nums = tuple(int(p) for p in text.lstrip("v").split("."))
    while len(nums) > 1 and nums[-1] == 0:
        nums = nums[:-1]
    return nums


def parse_model_id(mid: str) -> dict:
    """id → (линейка, версия). Хвостовые признаки скорости/усилия сняты с конца; версия —
    единственная часть вида v?ЦИФРЫ(.ЦИФРЫ)*; линейка — id с заменённой версией, вместе
    с префиксом провайдера (openai/…, у pi — провайдер/…). Нет версии — unversioned,
    больше одной числовой части — ambiguous_version (отказ закрытый). part — номер части
    с версией в id после последнего «/» (хвосты в счёт не входят: они в конце)."""
    prefix, sep, model = mid.rpartition("/")
    parts = _without_tails(model)
    found = [i for i, part in enumerate(parts) if VERSION_PART.fullmatch(part)]
    parsed = {"reason": "ambiguous_version", "line": None, "version": None, "version_text": None, "part": None}
    valid_id = len(mid) <= MODEL_ID_MAX_CHARS and CATALOG_ID.fullmatch(mid)
    if not found and valid_id:
        parsed["reason"] = "unversioned"
    if len(found) == 1:
        i = found[0]
        parsed["line"] = prefix + sep + "-".join(parts[:i] + [LINE_MARK] + parts[i + 1:])
        if valid_id and BOUNDED_VERSION.fullmatch(parts[i]):
            parsed.update(reason=None, version=version_key(parts[i]), version_text=parts[i], part=i)
    return parsed


def _without_tails(model: str) -> list[str]:
    parts = model.split("-")
    while len(parts) > 1 and parts[-1] in SPEED_EFFORT_TAILS:
        parts.pop()
    return parts


def default_catalog_id(block: dict) -> str:
    """id по умолчанию: с префиксом провайдера у pi и с id усилия у agy/cursor-agent."""
    cli = block["cli"]
    key = block["default_model"]
    spec = block["models"][key]
    model = spec.get("id", key)
    efforts = spec.get("efforts") or {}
    level = spec.get("default_effort")
    if level is not None and (not isinstance(efforts, dict) or level not in efforts):
        # как в hw_run.py: уровень вне карты efforts — запуск отказывает, сравнивать нечего
        raise ValueError("invalid default effort")
    if cli in ("agy", "cursor-agent"):
        if efforts or level is not None:
            if level is None or level not in efforts:
                raise ValueError("invalid default effort")
            return efforts[level]
    if cli == "pi":
        provider = block.get("provider")
        if not isinstance(provider, str) or not CATALOG_ID.fullmatch(provider):
            raise ValueError("invalid provider")
        return provider + "/" + model
    return model


class ModelRefused(Exception):
    """Отказ запуска модели; kind: unknown | disabled | runtime."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


class RegistryError(Exception):
    """Реестр не читается или не разбирается."""


@lru_cache(maxsize=8)
def _yaml_by_text(text: str):
    return yaml.safe_load(text)


def _safe_load(text: str):
    """yaml.safe_load с кэшем по содержимому: один и тот же текст реестра разбирается один раз
    (список `hw-run models --all` проверяет сотни пар и шёл минуты). Ключ — сам текст, поэтому
    правка файла сразу даёт новый разбор; копия защищает кэш от изменений вызывающего."""
    return copy.deepcopy(_yaml_by_text(text))


def registry_path() -> Path:
    env = os.environ.get("HW_MODEL_REGISTRY")
    return Path(env) if env else Path(__file__).resolve().parents[1] / "models.yaml"


_SNAPSHOT: contextvars.ContextVar = contextvars.ContextVar("model_registry_snapshot", default=None)


@contextlib.contextmanager
def snapshot():
    """Внутри блока реестр, обзор и журнал подъёмов читаются по одному разу, при первом вопросе; вне
    блока — каждый раз заново. Для показа: `hw-run models` спрашивает реестр больше тысячи раз. Запуски, пробы и запись — без снимка."""
    held: dict = {}
    token = _SNAPSHOT.set(held)
    try:
        yield
    finally:
        _SNAPSHOT.reset(token)
        held["closed"] = True  # задача asyncio, созданная в блоке, унаследовала снимок и живёт дольше


def _open_snapshot() -> dict | None:
    held = _SNAPSHOT.get()
    return None if held is None or "closed" in held else held


def _held(name, read):
    """Прочитанное read() — внутри snapshot() одно на блок. Исключение не запоминается; «не читается» у обзора и журнала — ответ, а не исключение."""
    held = _open_snapshot()
    if held is None:
        return read()
    if name not in held:
        held[name] = read()
    return held[name]


def _parse(text: str) -> dict:
    try:
        data = _safe_load(text)
    except yaml.YAMLError as exc:
        raise RegistryError(f"реестр не разбирается: {exc}") from exc
    models = data.get("models", {}) if isinstance(data, dict) else None
    models = {} if models is None and isinstance(data, dict) else models  # пустой `models:`
    if not isinstance(models, dict):
        raise RegistryError("реестр: models должен быть словарём id -> запись")
    for mid, entry in models.items():
        if not isinstance(entry, dict):
            raise RegistryError(f"реестр: запись {mid} не словарь")
        if entry.get("status", "enabled") not in STATUSES:
            raise RegistryError(f"реестр: {mid}: status вне {STATUSES}")
        if entry.get("status") == "disabled" and not str(entry.get("disabled_reason") or "").strip():
            raise RegistryError(f"реестр: {mid}: status: disabled требует disabled_reason")
        rts = entry.get("runtimes")
        if not isinstance(rts, list) or not all(isinstance(r, str) for r in rts):
            raise RegistryError(f"реестр: {mid}: runtimes должен быть списком строк")
        paid_rts = entry.get("paid_runtimes", [])
        if not isinstance(paid_rts, list) or not all(isinstance(r, str) and r in rts for r in paid_rts):
            raise RegistryError(f"реестр: {mid}: paid_runtimes должен быть подмножеством runtimes")
        route_rts = entry.get("route_only_runtimes", [])
        if not isinstance(route_rts, list) or not all(isinstance(r, str) and r in rts for r in route_rts):
            raise RegistryError(f"реестр: {mid}: route_only_runtimes должен быть подмножеством runtimes")
    return models


def _read_data() -> dict:
    return copy.deepcopy(_held("data", _parse_data))


def _registry_text() -> str:
    """Текст реестра. Внутри snapshot() первый же верный YAML держится до конца блока: и исходные
    данные, и модели строятся по нему."""
    held = _open_snapshot()
    if held is not None and "text" in held:
        return held["text"]
    text = registry_path().read_text(encoding="utf-8")
    if held is not None:
        with contextlib.suppress(yaml.YAMLError):  # неверный YAML не запоминается, об ошибке скажет вызывающий
            _safe_load(text)
            held["text"] = text
    return text


def _parse_data() -> dict:
    try:
        data = _safe_load(_registry_text())
    except (OSError, yaml.YAMLError) as exc:
        raise RegistryError("family registry is unreadable") from exc
    if not isinstance(data, dict):
        raise RegistryError("family registry must be a map")
    return data


# --- обзор моделей: версии семейств по программам -------------------------------------------------
# Решение владельца 23.11.2026: hw-run сам видит новые модели в каждой программе и берёт их.
# Граница координатора: подхватывается только бесплатная версия ТОГО ЖЕ семейства и того же
# провайдера в той же программе, что уже разрешены, и только после успешной пробы. Платное,
# новое семейство и нового провайдера обзор не подключает — их показывает `hw-run models`.
# Файл обзора (HW_RUN_MODELS_DISCOVERED, иначе $XDG_STATE_HOME/hw-run/models_discovered.json)
# пишет только tools/hw-run/models_discovered.py (`hw-run models --refresh` и `--probe`);
# реестр его читает. Нет файла, он старше семи суток, неверен или старого формата (v1) —
# рецепт как в models.yaml; записи подъёмов версий живут в promotions.jsonl рядом с ним.

DISCOVERED_VERSION = 2  # v1 successes did not require a confined native probe
DISCOVERED_MAX_AGE_S = 7 * 86400
DISCOVERED_MAX_BYTES = 1024 * 1024
PROBE_INTERVAL_S = 86400  # проба не чаще раза в сутки на модель

# Записи подъёмов версий (PR-4): кто и когда поднял версию, чем это кончилось. Файл рядом с
# обзором, пишет tools/hw-run/models_discovered.py (проба, проверка откатов, команда снятия);
# реестр его только читает — откаченная версия не поднимается, а нечитаемый или обрезанный
# журнал закрывает подъём вовсе (fail closed).
PROMOTIONS_FILE = "promotions.jsonl"
PROMOTIONS_MAX_BYTES = 64 * 1024
# Свёртка читает переполненный файл целиком: рабочий лимит читателя для неё не годится
# (возврат ревью 2: с тем же лимитом свёртка видела пустой файл и не сворачивала никогда).
PROMOTIONS_COMPACT_MAX_BYTES = 16 * PROMOTIONS_MAX_BYTES
# Лимит числа записей — только у свёртки (возврат ревью 3: с ним же у читателя под лимитом
# байт терялась самая старая запись — единственный откат версии становился подъёмом снова).
PROMOTIONS_MAX_RECORDS = 200
PROMOTE, DEMOTE, CONFIRM, CLEAR = "promote", "demote", "confirm", "clear"
PROMOTION_KINDS = (PROMOTE, DEMOTE, CONFIRM, CLEAR)
_PROMOTION_STATUS = {PROMOTE: "pending", CONFIRM: "confirmed", DEMOTE: "demoted", CLEAR: "cleared"}
PROBE_OK = "ok"
# У agy и cursor-agent уровень усилия — отдельный id каталога: новой версии нужны её собственные id уровней.
LEVELED_RUNTIMES = ("agy", "cursor-agent")
# Plan/ask can still read. Every supported probe runs inside pasta + bwrap with private state;
# --agent selects one link but does not widen permissions. See docs/HW_RUN_MODELS.md.
TOOLLESS_RUNTIMES = ("pi",)
CONFINED_PROBE_RUNTIMES = ("pi", "agy", "codex", "claude", "cursor-agent", "opencode2")
_RUNTIME_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}\Z")
# Причины отказа программы и провала пробы — короткие машинные метки; в текст hw-run они идут как есть.
_SAFE_NOTE = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
_REVIEW_CACHE: dict = {}  # {"key": (путь, inode, mtime_ns, размер), "value": (обзор | None, причина | None)}
_PROMOTIONS_CACHE: dict = {}  # тот же кэш по файлу для записей подъёмов


def discovered_path() -> Path:
    env = os.environ.get("HW_RUN_MODELS_DISCOVERED")
    if env:
        return Path(env)
    root = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(root) / "hw-run" / "models_discovered.json"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _time_pair(stamp, epoch, now: float) -> None:
    """ISO-время с зоной и epoch согласованы (в пределах секунды) и не из будущего (допуск
    5 минут); иначе ValueError."""
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        raise ValueError("time_invalid") from None
    if (parsed.tzinfo is None or isinstance(epoch, bool) or not isinstance(epoch, (int, float))
            or not math.isfinite(epoch) or epoch < 0 or abs(parsed.timestamp() - epoch) > 1
            or now - epoch < -300):
        raise ValueError("time_invalid")


def _iso_stamp(stamp, now: float) -> None:
    """ISO-время с зоной, не из будущего."""
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        raise ValueError("time_invalid") from None
    if parsed.tzinfo is None or now - parsed.timestamp() < -300:
        raise ValueError("time_invalid")


def _catalog_id(mid) -> bool:
    return isinstance(mid, str) and len(mid) <= MODEL_ID_MAX_CHARS and CATALOG_ID.fullmatch(mid) is not None


def safe_note(text) -> bool:
    return isinstance(text, str) and _SAFE_NOTE.fullmatch(text) is not None


class Discovered:
    """Валидный обзор: каталоги программ со временем и ошибками, пробы. Только чтение."""

    def __init__(self, payload: dict):
        self.payload = payload
        self._ids = {cli: frozenset(record["ids"]) for cli, record in payload["runtimes"].items()}
        self._lines: dict[tuple[str, str | None], dict[str, list]] = {}

    @property
    def checked_at(self) -> str:
        return self.payload["checked_at"]

    @property
    def checked_at_epoch(self) -> float:
        return self.payload["checked_at_epoch"]

    @property
    def previous_checked_at(self) -> str | None:
        return self.payload["previous_checked_at"]

    def runtime(self, cli: str) -> dict:
        return self.payload["runtimes"].get(cli) or {}

    def error(self, cli: str) -> str | None:
        return self.runtime(cli).get("error")

    def fresh(self, cli: str, now: float) -> bool:
        """Каталог программы прочитан не старше семи суток (и не из будущего)."""
        epoch = self.runtime(cli).get("checked_at_epoch")
        return epoch is not None and -300 <= now - epoch <= DISCOVERED_MAX_AGE_S

    def catalog(self, cli: str, now: float | None = None) -> frozenset[str] | None:
        """id каталога программы или None: не прочитан, ошибка давняя, запись устарела."""
        if not self.fresh(cli, time.time() if now is None else now):
            return None
        return self._ids.get(cli, frozenset())

    def probe(self, cli: str, mid: str) -> dict | None:
        return (self.payload["probes"].get(cli) or {}).get(mid)

    def lines(self, cli: str, provider: str | None = None, *, now: float | None = None) -> dict[str, list] | None:
        """Линейка → [(версия, текст версии, id каталога)] по возрастанию версии. Линейка считается
        по части id после последнего «/», поэтому у pi провайдер в линейку не входит; фильтр по
        провайдеру — отдельным аргументом. Каталог нечитаем — None."""
        catalog = self.catalog(cli, now)
        if catalog is None:
            return None
        key = (cli, provider)
        if key not in self._lines:
            index: dict[str, list] = {}
            for mid in sorted(catalog):
                if provider is not None and not mid.startswith(provider + "/"):
                    continue
                parsed = parse_model_id(mid.rpartition("/")[2] if cli == "pi" else mid)
                if parsed["reason"] is None:
                    index.setdefault(parsed["line"], []).append((parsed["version"], parsed["version_text"], mid))
            self._lines[key] = index
        return self._lines[key]


def validate_review(payload, *, now: float | None = None) -> Discovered:
    """Проверка обзора на входе: форма, id по грамматике каталога, согласованное время, короткие
    метки причин. Неверен — ValueError (вызывающий считает обзора нет)."""
    now = time.time() if now is None else now
    try:
        if not isinstance(payload, dict) or payload["version"] != DISCOVERED_VERSION:
            raise ValueError("version")
        _time_pair(payload["checked_at"], payload["checked_at_epoch"], now)
        if payload["previous_checked_at"] is not None:
            _iso_stamp(payload["previous_checked_at"], now)
        runtimes, probes = payload["runtimes"], payload["probes"]
        if not isinstance(runtimes, dict) or not isinstance(probes, dict):
            raise ValueError("shape")
        for cli, record in runtimes.items():
            if (not isinstance(cli, str) or not _RUNTIME_NAME.fullmatch(cli) or not isinstance(record, dict)
                    or set(record) != {"ids", "checked_at", "checked_at_epoch", "error", "added"}):
                raise ValueError("runtime")
            ids, error = record["ids"], record["error"]
            if not isinstance(ids, list) or not all(map(_catalog_id, ids)) or ids != sorted(set(ids)):
                raise ValueError("ids")
            if error is not None and not safe_note(error):
                raise ValueError("error")
            added = record["added"]
            if not isinstance(added, list) or any(mid not in ids for mid in added):
                raise ValueError("added")
            if record["checked_at_epoch"] is None and record["checked_at"] is None:
                if error is None or ids:
                    raise ValueError("catalog without a time")
            else:
                _time_pair(record["checked_at"], record["checked_at_epoch"], now)
        for cli, rows in probes.items():
            if not isinstance(cli, str) or cli not in runtimes or not isinstance(rows, dict):
                raise ValueError("probes")
            for mid, record in rows.items():
                if (not _catalog_id(mid) or not isinstance(record, dict)
                        or set(record) != {"status", "at", "at_epoch", "reason"}):
                    raise ValueError("probe")
                _time_pair(record["at"], record["at_epoch"], now)
                reason = record["reason"]
                if (record["status"] not in (PROBE_OK, "failed")
                        or (record["status"] == PROBE_OK) != (reason is None)
                        or (reason is not None and not safe_note(reason))):
                    raise ValueError("probe status")
    except (KeyError, TypeError) as exc:
        raise ValueError("review invalid") from exc
    return Discovered(payload)


def _review_reject_note(payload) -> str:
    """Почему обзор не годится: старый формат v1 (его пробы не были изолированными — успешные
    v1-пробы не подключают) или неверный формат."""
    return "старый формат (v1)" if isinstance(payload, dict) and payload.get("version") == 1 else "неверный формат"


def _load_review(path, now: float) -> tuple[Discovered | None, str | None]:
    payload = None
    try:
        payload = _read_json(path, DISCOVERED_MAX_BYTES)
        return validate_review(payload, now=now), None
    except FileNotFoundError:
        return None, "нет файла"
    except OSError:
        return None, "не читается"
    except (ValueError, OverflowError, RecursionError):
        return None, _review_reject_note(payload)


def reset_discovered() -> None:
    """Сброс кэша обзора и записей подъёмов (тесты, смена файла тем же содержанием)."""
    _REVIEW_CACHE.clear()
    _PROMOTIONS_CACHE.clear()


def discovered(now: float | None = None) -> tuple[Discovered | None, str]:
    """(обзор, почему его нет): None и причина — обзора нет, он не читается, неверен или старше
    семи суток. Кэш по файлу: подмена файла (другой inode, размер или время) даёт новый разбор."""
    now = time.time() if now is None else now
    review, note = _held("review", lambda: _cached_review(now))
    if review is not None and not -300 <= now - review.checked_at_epoch <= DISCOVERED_MAX_AGE_S:
        return None, "старше 7 суток"
    return review, note


def _cached_review(now: float) -> tuple[Discovered | None, str | None]:
    path = discovered_path()
    try:
        info = os.stat(path)
        stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        stamp = None
    key = (str(path), stamp)
    if _REVIEW_CACHE.get("key") != key:
        _REVIEW_CACHE.clear()
        _REVIEW_CACHE.update(key=key, value=_load_review(path, now))
    return _REVIEW_CACHE["value"]


def read_discovered(path, *, now: float | None = None, max_age_s: int | None = DISCOVERED_MAX_AGE_S):
    """Обзор из указанного файла или None: нет файла, не читается (симлинк, FIFO, велик),
    неверный формат, старше max_age_s. max_age_s=None — свежесть не проверяется (письму нужен
    прежний обзор и после семи суток: с ним сравнивается «новое с прошлого обзора»)."""
    now = time.time() if now is None else now
    review, _ = _load_review(path, now)
    if review is None or (max_age_s is not None
                          and not -300 <= now - review.checked_at_epoch <= max_age_s):
        return None
    return review


# --- записи подъёмов версий -----------------------------------------------------------------------


def promotions_path() -> Path:
    """Файл записей подъёмов — рядом с обзором (HW_RUN_MODELS_DISCOVERED или state home).
    Пишет tools/hw-run/models_discovered.py (проба, ночная проверка откатов, --clear-demote)."""
    return discovered_path().with_name(PROMOTIONS_FILE)


def validate_promotion(row) -> None:
    """Форма записи подъёма; неверна — ValueError (писатель отказывает, читатель строку
    пропускает). Поля: kind, связка (семейство, программа, провайдер), прежний и новый ключ
    умолчания, время; reason и task_type — короткие метки или их нет."""
    if not isinstance(row, dict) or row.get("kind") not in PROMOTION_KINDS:
        raise ValueError("kind")
    for field in ("family", "runtime", "from", "to"):
        if not isinstance(row.get(field), str) or not row[field]:
            raise ValueError(field)
    if (_SAFE_NOTE.fullmatch(row["family"]) is None
            or _RUNTIME_NAME.fullmatch(row["runtime"]) is None
            or not (_catalog_id(row["from"]) and _catalog_id(row["to"]))):
        raise ValueError("name")
    provider = row.get("provider")
    if provider is not None and (not isinstance(provider, str) or _SAFE_NOTE.fullmatch(provider) is None):
        raise ValueError("provider")
    ts = row.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts) or ts < 0:
        raise ValueError("ts")
    for field in ("reason", "task_type"):
        if row.get(field) is not None and not safe_note(row[field]):
            raise ValueError(field)


def promotion_record(kind: str, family: str, runtime: str, from_id: str, to_id: str, reason: str | None,
                     *, provider: str | None = None, task_type: str | None = None,
                     now: float | None = None) -> dict:
    """Одна готовая запись подъёма, уже проверенная формой (ValueError — не годится)."""
    record = {"ts": time.time() if now is None else float(now), "kind": kind, "family": family,
              "runtime": runtime, "provider": provider, "from": from_id, "to": to_id,
              "reason": reason, "task_type": task_type}
    validate_promotion(record)
    return record


def _parse_promotion_rows(raw: str) -> list[dict]:
    """Валидные строки журнала, старые первыми; битая строка — её нет (полный разбор и
    приговор журналу — в _promotions_state)."""
    rows = []
    for line in raw.splitlines():
        try:
            row = json.loads(line, object_pairs_hook=_unique_object)
            validate_promotion(row)
        except ValueError:
            continue
        rows.append(row)
    return rows


def read_promotions(path=None) -> list[dict]:
    """Записи подъёмов, старые первыми: нет файла, не читается (симлинк, не файл, велик) или
    битые строки — их нет. Лимит числа записей не у читателя, а у свёртки (возврат ревью 3:
    с ним под лимитом байт терялась самая старая запись — откат). Только чтение."""
    target = Path(path) if path is not None else promotions_path()
    if _open_snapshot() is not None:
        return _parse_promotion_rows(_promotions_state(target)[2] or "")
    try:
        raw = _read_regular(target, PROMOTIONS_MAX_BYTES).decode("utf-8")
    except (OSError, ValueError, UnicodeDecodeError):
        return []
    return _parse_promotion_rows(raw)


def read_promotions_full(path) -> list[dict]:
    """Все валидные записи без рабочего лимита байт — для свёртки переполненного файла.
    Запасной потолок PROMOTIONS_COMPACT_MAX_BYTES бережёт память; недоступный или больший
    файл — пустой список, как у read_promotions."""
    try:
        raw = _read_regular(Path(path), PROMOTIONS_COMPACT_MAX_BYTES).decode("utf-8")
    except (OSError, ValueError, UnicodeDecodeError):
        return []
    return _parse_promotion_rows(raw)


def _promotions_state(target: Path) -> tuple[dict, bool, str | None]:
    return _held(("promotions", str(target)), lambda: _cached_promotions(target))


def _cached_promotions(target: Path) -> tuple[dict, bool, str | None]:
    """(view, журнал нечитаем, прочитанный текст) с кэшем по штампу файла, как у обзора. Нечитаем: файл есть, а
    доверять ему нельзя — не разбирается (велик, симлинк, не UTF-8), обрезан (последняя строка
    без завершающего перевода строки — запись дописана не вся) или валидных записей нет при
    непустом файле. Нечитаемому журналу не верят: view пуст, подъём закрыт (fail closed,
    возврат ревью 2), а вывод моделей и ночная проверка это показывают."""
    try:
        info = os.stat(target)
        stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        stamp = None
    key = (str(target), stamp)
    if _PROMOTIONS_CACHE.get("key") != key:
        _PROMOTIONS_CACHE.clear()
        view: dict = {}
        broken = False
        try:
            raw = _read_regular(target, PROMOTIONS_MAX_BYTES).decode("utf-8")
        except FileNotFoundError:
            raw = None  # журнала нет — записей просто нет, это не брак
        except (OSError, ValueError, UnicodeDecodeError):
            raw, broken = None, True
        if raw:  # пустой файл — записей нет, тоже не брак
            rows = _parse_promotion_rows(raw)
            if not rows or not raw.endswith("\n"):
                broken = True  # записей нет при непустом файле либо обрезана последняя строка
            if not broken:
                for row in rows:  # последняя запись про версию побеждает; лимит числа — у свёртки
                    view.setdefault((row["family"], row["runtime"], row.get("provider")), {})[row["to"]] = row
        _PROMOTIONS_CACHE.update(key=key, value=view, broken=broken, raw=raw)
    return _PROMOTIONS_CACHE["value"], _PROMOTIONS_CACHE["broken"], _PROMOTIONS_CACHE["raw"]


def promotions_view(path=None) -> dict:
    """{(семейство, программа, провайдер): {ключ новой версии: последняя запись про неё}};
    нечитаемому журналу не верят — пустой view, причину называет promotions_broken."""
    target = Path(path) if path is not None else promotions_path()
    return _promotions_state(target)[0]


def promotions_broken(path=None) -> bool:
    """Журнал записей есть, а доверять ему нельзя (обрезан, не читается, валидных записей
    нет): откатов и подтверждений не видно — подъём закрывается (fail closed), вывод моделей
    и ночная проверка это показывают. Нет файла или он пуст — False."""
    target = Path(path) if path is not None else promotions_path()
    return _promotions_state(target)[1]


def promotion_status(record: dict | None) -> str | None:
    """Статус версии по её последней записи: pending (ждёт проверки), confirmed (проверка
    пройдена), demoted (откат), cleared (владелец вернул подъём). Записи нет — None."""
    return None if record is None else _PROMOTION_STATUS[record["kind"]]


def build_review(previous: Discovered | None, catalogs: dict[str, set[str] | None],
                 errors: dict[str, str | None], *, now: float | None = None) -> dict:
    """Новый обзор из каталогов этой проверки (None — программа не ответила; причина в errors)
    и прежнего обзора: не прочитанная программа сохраняет последний удачный каталог не старше
    семи суток (с причиной сбоя). История проб хранится отдельно от каталога по (runtime, id)
    и переживает исчезновение модели; записи старше семи суток отбрасываются.
    Возвращённый словарь проверен тем же валидатором, что и при чтении."""
    now = time.time() if now is None else now
    runtimes: dict[str, dict] = {}
    probes: dict[str, dict] = {}
    for cli in sorted(set(catalogs) | set(errors)):
        old = previous.runtime(cli) if previous is not None else {}
        old_fresh = old.get("checked_at_epoch") is not None and now - old["checked_at_epoch"] <= DISCOVERED_MAX_AGE_S
        if catalogs.get(cli) is not None:
            ids = sorted(catalogs[cli])
            # «новое с прошлого обзора» — только от записанного прежде каталога этой программы;
            # первый обзор не считает новым весь каталог
            had_before = old.get("checked_at_epoch") is not None
            runtimes[cli] = {"ids": ids, "checked_at": _iso(now), "checked_at_epoch": now, "error": None,
                             "added": sorted(set(ids) - set(old["ids"])) if had_before else []}
        elif old_fresh:
            runtimes[cli] = {**old, "error": errors.get(cli) or "unknown"}
        else:
            runtimes[cli] = {"ids": [], "checked_at": None, "checked_at_epoch": None,
                             "error": errors.get(cli) or "unknown", "added": []}
    for cli, rows in (previous.payload["probes"].items() if previous is not None else ()):
        if cli not in runtimes:
            continue
        kept = {mid: record for mid, record in rows.items()
                if now - record["at_epoch"] <= DISCOVERED_MAX_AGE_S}
        if kept:
            probes[cli] = kept
    payload = {"version": DISCOVERED_VERSION, "checked_at": _iso(now), "checked_at_epoch": now,
               "previous_checked_at": previous.checked_at if previous is not None else None,
               "runtimes": runtimes, "probes": probes}
    validate_review(payload, now=now)
    return payload


def set_probe(payload: dict, cli: str, mid: str, status: str, reason: str | None, *,
              now: float | None = None) -> dict:
    """Копия обзора с записью одной пробы; форма проверяется тем же валидатором, что и при чтении."""
    now = time.time() if now is None else now
    updated = {**payload, "probes": {name: dict(rows) for name, rows in payload["probes"].items()}}
    updated["probes"].setdefault(cli, {})[mid] = {
        "status": status, "at": _iso(now), "at_epoch": now, "reason": reason}
    return validate_review(updated, now=now).payload


def _launch_id(block: dict) -> str:
    """id, который рецепт отправляет в реестр: id записи или её ключ (у pi — без провайдера)."""
    key = block["default_model"]
    return (block["models"].get(key) or {}).get("id", key)


def _paid(block: dict, family: str, cli: str, data: dict) -> bool:
    """Деньги закрыты до любого обзора: явная запись текущей модели (cost, paid_runtimes),
    paid_runtimes семейства, маршрут openrouter."""
    launch = _launch_id(block)
    entry = data.get("models", {}).get(launch)
    return bool((entry and money_refusal(launch, entry, runtime=cli))
                or cli in data.get("families", {}).get(family, {}).get("paid_runtimes", [])
                or "openrouter" in str(block.get("provider") or "").lower())


def _provider_prefix(mid: str) -> str:
    """Часть id до первого «/»; пусто, если провайдера в id нет."""
    return mid.partition("/")[0] if "/" in mid else ""


def adoptable(recipe: dict, runtime: str, model_id_after_alias: str, effort_id: str | None, *,
              family: str, data: dict, base: dict) -> bool:
    """Можно ли подхватить id ПОСЛЕ алиаса рецепта и (если есть) конкретный id уровня усилия.

    Как обычный запуск: money_refusal на базовый id и на id уровня; тот же префикс провайдера
    и тот же шаблон семейства, что у умолчания. Очередь проб и выбор версии — только через неё."""
    expected_prefix = _provider_prefix(base["line"] or "")
    for raw in dict.fromkeys(x for x in (model_id_after_alias, effort_id) if isinstance(x, str) and x):
        # У pi линейка считается по части после «/», как в Discovered.lines.
        body = raw.rpartition("/")[2] if runtime == "pi" else raw
        parsed = parse_model_id(body)
        if parsed["reason"] is not None or parsed["line"] != base["line"]:
            return False
        if runtime == "pi":
            provider = recipe.get("provider")
            if provider and "/" in raw and not raw.startswith(provider + "/"):
                return False
        elif _provider_prefix(raw) != expected_prefix:
            return False
        bare = raw.rpartition("/")[2]
        for candidate in dict.fromkeys((raw, bare)):
            entry = data.get("models", {}).get(candidate)
            if money_refusal(candidate, entry, runtime=runtime):
                return False
    if runtime in data.get("families", {}).get(family, {}).get("paid_runtimes", []):
        return False
    if "openrouter" in str(recipe.get("provider") or "").lower():
        return False
    return True


def can_adopt(mid: str, *, cli: str, block: dict, family: str, data: dict, base: dict) -> bool:
    """Совместимость: проверка одного id каталога — через adoptable(model_id, effort_id)."""
    if cli == "pi":
        bare = mid.rpartition("/")[2]
        return adoptable(block, cli, bare, mid if "/" in mid else None,
                         family=family, data=data, base=base)
    return adoptable(block, cli, mid, mid, family=family, data=data, base=base)


def _lift_allowed(block: dict, family: str, cli: str, data: dict) -> bool:
    """Обзор подключает только уже разрешённое: текущая модель не выключена и не «только явный
    запрос» (явная запись сильнее обзора), маршрут семейства в этой программе не платный."""
    entry = data.get("models", {}).get(_launch_id(block))
    if entry and (entry.get("status", "enabled") == "disabled" or entry.get("auto_pick", True) is False):
        return False
    return not _paid(block, family, cli, data)


def _rebase(text: str, base: dict, version_text: str) -> str:
    """Тот же id с другой версией: wig-5.3 → wig-5.4, acme/wig-5.3-high → acme/wig-5.4-high."""
    prefix, sep, model = text.rpartition("/")
    parts = model.split("-")
    parts[base["part"]] = version_text
    return prefix + sep + "-".join(parts)


def _lifted_recipe(block: dict, base: dict, version_text: str, cli: str,
                   catalog: frozenset[str]) -> dict | None:
    """Рецепт с умолчанием новой версии: ключ, id и id уровней той же линейки получают новую
    версию, прежняя модель остаётся явно выбираемой. None — рецепт не шаблонный (версия ключа
    не та, что запускается) или у новой версии нет уровня по умолчанию."""
    def follows(text) -> bool:
        parsed = parse_model_id(text) if isinstance(text, str) else None
        return (parsed is not None and parsed["reason"] is None and parsed["line"] == base["line"]
                and parsed["version"] == base["version"])

    key = block["default_model"]
    spec = block["models"].get(key) or {}
    new_key = _rebase(key, base, version_text) if follows(key) else key
    if new_key == key:
        return None
    lifted = dict(spec)
    if follows(spec.get("id")):
        lifted["id"] = _rebase(spec["id"], base, version_text)
    efforts = spec.get("efforts")
    if isinstance(efforts, dict):
        levels = {}
        for level, token in efforts.items():
            if isinstance(token, str) and follows(token):
                variant = _rebase(token, base, version_text)
                if cli in LEVELED_RUNTIMES and variant not in catalog:
                    continue  # этого уровня у новой версии в каталоге нет
                levels[level] = variant
            else:
                levels[level] = token
        lifted["efforts"] = levels
        if lifted.get("default_effort") is not None and lifted["default_effort"] not in levels:
            return None
    models = dict(block["models"])
    models.setdefault(new_key, lifted)  # явная запись этой версии в рецепте остаётся как есть
    return {**block, "default_model": new_key,
            "models": {new_key: models[new_key], **{name: item for name, item in models.items() if name != new_key}}}


def _probe_targets(block: dict, catalog: frozenset[str], *, family: str, data: dict,
                   base: dict) -> list[dict]:
    """Цели пробы ПОСЛЕ алиаса рецепта: [{effort, model_id, id}] — только adoptable и в каталоге.
    У agy/cursor-agent — каждый id уровня; у pi без провайдера — все провайдеры этой версии
    (для `_load`/family_block без provider); очередь проб с provider — один id."""
    cli = block["cli"]
    key = block["default_model"]
    spec = block["models"].get(key) or {}
    model_id = spec.get("id", key)
    out = []
    if cli in LEVELED_RUNTIMES:
        for level, token in (spec.get("efforts") or {}).items():
            if not isinstance(token, str) or token not in catalog:
                continue
            if adoptable(block, cli, model_id, token, family=family, data=data, base=base):
                out.append({"effort": level, "model_id": model_id, "id": token})
        return out
    if cli == "pi" and not block.get("provider"):
        for mid in sorted(catalog):
            if mid.rpartition("/")[2] != model_id:
                continue
            if adoptable(block, cli, model_id, mid, family=family, data=data, base=base):
                out.append({"effort": spec.get("default_effort"), "model_id": model_id, "id": mid})
        return out
    try:
        launched = default_catalog_id(block)
    except (KeyError, TypeError, ValueError):
        return []
    if launched not in catalog:
        return []
    if adoptable(block, cli, model_id, launched, family=family, data=data, base=base):
        out.append({"effort": spec.get("default_effort"), "model_id": model_id, "id": launched})
    return out


def _newer_versions(block: dict, family: str, data: dict, state: Discovered, now: float) -> list[dict]:
    """Версии линейки умолчания новее умолчания и не ниже latest: от новой к старой.
    Элемент: version, version_text, block (рецепт с алиасом), targets (adoptable id после алиаса),
    default_id (id уровня/запуска по умолчанию)."""
    cli = block["cli"]
    base = parse_model_id(_launch_id(block))
    if base["reason"] is not None:
        return []  # без номера версии или версия неоднозначна: шаблона нет
    latest = parse_model_id(str(data.get("families", {}).get(family, {}).get("latest", "")))
    floor = base["version"]
    if latest["reason"] is None and latest["line"] == base["line"]:
        floor = max(floor, latest["version"])
    index = state.lines(cli, block.get("provider") if cli == "pi" else None, now=now)
    catalog = state.catalog(cli, now)
    if not index or catalog is None:
        return []
    found: dict[tuple[int, ...], dict] = {}
    for version, version_text, mid in index.get(base["line"], []):
        if version <= base["version"] or version < floor:
            continue
        # Черновой отбор по линейке каталога; окончательная проверка — adoptable после алиаса.
        parsed = parse_model_id(mid.rpartition("/")[2] if cli == "pi" else mid)
        if parsed["reason"] is not None or parsed["line"] != base["line"]:
            continue
        found.setdefault(version, {"version": version, "version_text": version_text})
    out = []
    for version in sorted(found, reverse=True):
        item = found[version]
        lifted = _lifted_recipe(block, base, item["version_text"], cli, catalog)
        if lifted is None:
            continue
        targets = _probe_targets(lifted, catalog, family=family, data=data, base=base)
        if not targets:
            continue
        try:
            default_id = default_catalog_id(lifted)
        except (KeyError, TypeError, ValueError):
            # pi без provider: любой провайдер этой версии; для подъёма достаточно одной пробы.
            default_id = targets[0]["id"] if len(targets) == 1 else None
        if default_id is None and cli == "pi" and not lifted.get("provider"):
            default_id = targets[0]["id"]  # _load без provider: первая adoptable
        if default_id is None:
            continue
        item.update(block=lifted, targets=targets, ids=[t["id"] for t in targets],
                    default_id=default_id)
        out.append(item)
    return out


def _effort_map_after_probes(yaml_block: dict, lifted: dict, cli: str, state: Discovered,
                            family: str, data: dict, base: dict, *, now: float) -> tuple[dict, dict] | None:
    """Спецификация новой версии для запуска и её подхваченные уровни: (spec, {уровень: id}).

    У agy и cursor-agent уровень усилия — отдельный id каталога. Карта усилий начинается с карты
    models.yaml: каждый уровень остаётся выбираемым, обзор не отказывает запрос уровня. Уровень
    заменяется на id новой версии, только если ЭТОТ id есть в каталоге программы, прошёл свою
    пробу и adoptable. Иначе уровень остаётся на id из models.yaml; уровня нет в models.yaml
    (его добавила явная запись новой версии) — его нет и здесь: id без каталога и пробы не
    выбирается никогда. None — уровень по умолчанию новой версии без своей успешной пробы."""
    key = lifted["default_model"]
    spec = dict(lifted["models"].get(key) or {})
    if cli not in LEVELED_RUNTIMES:
        return spec, {}
    efforts = spec.get("efforts")
    if not isinstance(efforts, dict):
        return spec, {}
    yaml_spec = yaml_block["models"].get(yaml_block["default_model"]) or {}
    levels = dict(yaml_spec.get("efforts") or {})
    adopted: dict[str, str] = {}
    catalog = state.catalog(cli, now) or frozenset()
    model_id = spec.get("id", key)
    for level, token in efforts.items():
        record = state.probe(cli, token) if isinstance(token, str) else None
        if (isinstance(token, str) and token in catalog and record is not None
                and record["status"] == PROBE_OK
                and adoptable(lifted, cli, model_id, token, family=family, data=data, base=base)):
            levels[level] = adopted[level] = token
    default = spec.get("default_effort")
    if default is not None and default not in adopted:
        return None
    return {**spec, "efforts": levels}, adopted


def _lift_candidates(block: dict, family: str, cli: str, data: dict, state: Discovered,
                     now: float, *, promotions: dict | None = None,
                     include_demoted: bool = False, recorded_only: bool = False) -> list[dict]:
    """Все версии, которые реестр может поставить умолчанию этой связки, — от новой к старой:
    та же проверка, что у выбора умолчания (проба id по умолчанию, явная запись models.yaml,
    карта уровней), но без остановки на первой. Откаченные (demote) версии пропускаются.
    Нечитаемый журнал — пусто: подъём закрыт (fail closed). Нужно записи подъёмов (PR-4a,
    инвариант 1): запись обязана стоять у КАЖДОЙ версии, которая может стать действующей
    (откат более новой возвращает предпоследнюю), — не только у текущей.
    include_demoted — не пропускать откаченные версии (заявление id реестру: откат
    возвращается словом владельца или снимается более новой, id остаётся заявленным).
    recorded_only — пропускать и версии без записи: путь выбора умолчания (family_block/
    _lifted, resolve_plan и всё, что выбирает умолчание) не возвращает версию без записи
    в журнале — запись раньше состояния (инвариант 1, возврат ревью 4, находка 1: обзор,
    приехавший без журнала — обновление с базового коммита, потерянные записи, — умолчанием
    не становится, умолчание — рецепт, пока запись не допишет обслуживание журнала).
    Писатели журнала берут список без этого флага: им нужны и ещё не записанные кандидаты."""
    if not _lift_allowed(block, family, cli, data):
        return []
    if promotions is None and promotions_broken():
        return []  # журналу записей не верят: подъём закрыт, отказ виден в выводе моделей
    known = (promotions_view() if promotions is None else promotions).get(
        (family, cli, block.get("provider")), {})
    base = parse_model_id(_launch_id(block))
    out: list[dict] = []
    for item in _newer_versions(block, family, data, state, now):
        status = promotion_status(known.get(item["block"]["default_model"]))
        if status == "demoted" and not include_demoted:
            continue  # откат: следующая по новизне прошедшая пробу версия
        if recorded_only and status is None:
            continue  # записи нет: версия не становится умолчанием (запись раньше состояния)
        # id по умолчанию; у pi без provider — любая успешная проба среди adoptable id версии
        probed = [(t["id"], state.probe(cli, t["id"])) for t in item["targets"]]
        record = next((r for mid, r in probed if r and r["status"] == PROBE_OK
                       and (mid == item["default_id"] or (cli == "pi" and not block.get("provider")))), None)
        if record is None:
            continue  # id по умолчанию не пробован или проба не удалась
        launch = _launch_id(item["block"])
        entry = data.get("models", {}).get(launch)
        if entry and (entry.get("status", "enabled") == "disabled" or entry.get("auto_pick", True) is False
                      or cli not in entry.get("runtimes", [])):
            continue  # явная запись новой версии в models.yaml сильнее обзора
        materialized = _effort_map_after_probes(block, item["block"], cli, state, family, data, base, now=now)
        if materialized is None:
            continue
        spec, adopted = materialized
        models = dict(item["block"]["models"])
        key = item["block"]["default_model"]
        models[key] = spec
        out.append({**item["block"], "models": models,
                    "discovered": {"family": family, "cli": cli, "version": item["version_text"],
                                   "from": block["default_model"], "probed_at": record["at"],
                                   # у agy/cursor-agent — подхваченные id уровней; прочие уровни идут по models.yaml
                                   **({"levels": adopted} if cli in LEVELED_RUNTIMES else {})}})
    return out


def _lifted(block: dict, family: str, cli: str, data: dict, state: Discovered, now: float,
            *, promotions: dict | None = None, confirmed_only: bool = False) -> dict:
    """Самая новая версия семейства в этой программе, у которой id по умолчанию прошёл пробу
    И есть запись в журнале подъёмов (первая из _lift_candidates с recorded_only). Откаченная
    (demote) версия не поднимается, пока не появится более новая или запись не снята
    владельцем. Версия без записи не поднимается вовсе (инвариант 1, возврат ревью 4, находка
    1: после обновления с базового коммита первый запуск не выбирает поднятую версию до
    появления записи — умолчание остаётся рецептом, пока запись не допишет обслуживание
    журнала). confirmed_only (рискованное ревью) не поднимает
    НИКАКУЮ версию обзора — умолчание остаётся по рецепту models.yaml: поднятая версия не
    заявлена реестру как обычная модель, и допуск подтверждённых подъёмов для рискованного
    ревью — отдельный следующий PR (инвариант PR-4a: рискованное ревью не едет на поднятую
    версию вовсе). Нечитаемый журнал (обрезан, не разбирается) закрывает подъём вовсе:
    откатов не видно — fail closed (возврат ревью 2)."""
    if confirmed_only:
        return block  # рискованное ревью: только рецепт models.yaml, подъём не используется
    candidates = _lift_candidates(block, family, cli, data, state, now, promotions=promotions,
                                  recorded_only=True)
    return candidates[0] if candidates else block


def _recipe(block: dict, data: dict) -> dict:
    """Рецепт семейства, как записан в models.yaml (без обзора моделей)."""
    try:
        families = data["families"]
        family = families[block["family"]]
        latest = {key: value["latest"] for key, value in families.items()}
        latest["latest"] = family["latest"]
        recipe = family["recipes"][block["cli"]]
        speed = block.get("speed")
        if speed:
            if block["cli"] != "opencode2" or speed not in family.get("speeds", []):
                raise RegistryError("family has no requested native speed")
            latest["latest"] += "-" + speed

        def expand(value):
            if isinstance(value, str):
                return value.format_map(latest)
            if isinstance(value, dict):
                return {expand(k): expand(v) for k, v in value.items()}
            if isinstance(value, list):
                return [expand(item) for item in value]
            return value

        return {**block, **expand(recipe)}
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise RegistryError("invalid family recipe") from exc


def family_block(block: dict, data: dict | None = None, *, confirmed_only: bool = False,
                 state: "Discovered | None" = None) -> dict:
    """Materialize a native recipe from one latest field; old synthetic rosters still work.
    Семейство без суффикса скорости берёт из обзора самую новую версию, прошедшую пробу
    И записанную в журнале подъёмов (promotions.jsonl): версии без записи умолчанием не
    становятся — умолчание остаётся рецептом, пока запись не появится (запись раньше
    состояния, инвариант 1 PR-4a круг 2). confirmed_only (рискованное ревью) не поднимает
    никакую версию — умолчание models.yaml (PR-4a; подтверждённые подъёмы для рискованного
    ревью — следующий PR).
    state — уже собранный обзор вместо чтения с диска: запись подъёмов считается до записи
    обзора по ещё не записанному состоянию (журнал раньше состояния, возврат ревью 2)."""
    if "family" not in block:
        return block
    data = _read_data() if data is None else data
    base = _recipe(block, data)
    if block.get("speed"):
        return base  # быстрый id — отдельная модель, её держит слово владельца (--fast-ok)
    now = time.time()
    if state is None:
        state, _ = discovered(now=now)
    if state is None:
        return base
    try:
        return _lifted(base, block["family"], block["cli"], data, state, now,
                       confirmed_only=confirmed_only)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return base  # обзор не мешает запуску по models.yaml


def lift_ids(block: dict, data: dict | None = None, state: "Discovered | None" = None) -> frozenset[str]:
    """Id всех версий обзора для программы (cli) этой связки по всем семействам (включая
    откаченные и без записи подъёма) — ровно те id, которыми реестр заявляет версии обзора
    себе (_recipes/_load). Рискованное ревью не запускает ни один из них (PR-4a, инвариант 3):
    итоговый ключ плана сверяется с этим множеством одной точкой после всех разрешений
    (hw_run._resolve_plan), включая явный --model версии, поднятой для другого семейства той
    же программы. Исключаются только id рецептов models.yaml этой программы."""
    cli = block.get("cli")
    if not isinstance(cli, str) or block.get("speed"):
        return frozenset()
    now = time.time()
    try:
        data = _read_data() if data is None else data
        if state is None:
            state, _ = discovered(now=now)
        if state is None:
            return frozenset()
        families = data.get("families") or {}
        own: set[str] = set()
        out: set[str] = set()
        for fam_name, fam_cfg in families.items():
            if not isinstance(fam_cfg, dict) or cli not in (fam_cfg.get("recipes") or {}):
                continue
            base = _recipe({"family": fam_name, "cli": cli}, data)
            # id рецептов models.yaml исключаются: у поднятой версии уровень без своей пробы
            # может остаться на id из models.yaml — это не подъём, а рецепт
            own.update(mid for key, spec in (base.get("models") or {}).items()
                       for mid in recipe_ids(cli, key, spec or {}) if isinstance(mid, str))
            for item in _lift_candidates(base, fam_name, cli, data, state, now,
                                         include_demoted=True):
                key = item["default_model"]
                spec = (item.get("models") or {}).get(key) or {}
                # id записи и id уровней — те же формы, которыми реестр заявляет id себе (_load)
                out.update(mid for mid in recipe_ids(cli, key, spec) if isinstance(mid, str))
        return frozenset(out - own)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, RegistryError):
        return frozenset()  # как у family_block: обзор не мешает запуску по models.yaml


def pending_probes(block: dict, state: Discovered, data: dict | None = None, *,
                   now: float | None = None) -> list[dict]:
    """Что пробовать: id после алиаса (и каждый id уровня у agy/cursor-agent) без пробы за сутки.
    От новой версии к старой; после успеха id по умолчанию более новой — старшие не ставятся.
    pi без provider в блоке — очередь пуста (провайдер пробы не определён).
    [{family, cli, version, id, effort, block}]."""
    now = time.time() if now is None else now
    data = _read_data() if data is None else data
    base = _recipe(block, data)
    family, cli = block["family"], block["cli"]
    if not _lift_allowed(base, family, cli, data):
        return []
    if cli == "pi" and not base.get("provider"):
        return []
    pending = []
    for item in _newer_versions(base, family, data, state, now):
        default_ok = False
        for target in item["targets"]:
            mid = target["id"]
            record = state.probe(cli, mid)
            if record and record["status"] == PROBE_OK:
                if mid == item["default_id"]:
                    default_ok = True
                continue
            if record and now - record["at_epoch"] < PROBE_INTERVAL_S:
                continue  # не чаще раза в сутки на модель
            pending.append({"family": family, "cli": cli, "version": item["version_text"],
                            "id": mid, "effort": target["effort"], "block": item["block"]})
        if default_ok:
            break  # более новая с успешной пробой умолчания — старшие не нужны
    return pending


def probe_plan(block: dict, effort: str | None = None) -> dict:
    """План запуска пробы: id и уровень усилия (по умолчанию — default_effort рецепта).
    Хватает для probe_argv / verify_runtime."""
    cli = block["cli"]
    key = block["default_model"]
    spec = block["models"].get(key) or {}
    efforts = spec.get("efforts") or {}
    level = effort if effort is not None else spec.get("default_effort")
    token = efforts.get(level) if isinstance(efforts, dict) and level in efforts else None
    base = spec.get("id", key)
    return {"cli": cli, "provider": block.get("provider"), "model_key": key,
            "resolved_model_id": base if cli in ("pi", "opencode2", "codex", "claude") else (token or base),
            "requested_effort": level, "native_effort_token": token, "efforts": dict(efforts)}


def _model_line(line: str) -> str:
    """Линейка без префикса провайдера (после последнего «/»)."""
    return line.rpartition("/")[2]


def _family_lines(data: dict) -> dict[str, list[tuple[dict, bool, str]]]:
    """По программам — (линейка умолчания семейства, платный маршрут в этой программе, семейство)."""
    out: dict[str, list] = {}
    for name, family in data.get("families", {}).items():
        for cli in family.get("recipes", {}):
            try:
                base = _recipe({"family": name, "cli": cli}, data)
            except RegistryError:
                continue
            parsed = parse_model_id(_launch_id(base))
            if parsed["reason"] is None:
                out.setdefault(cli, []).append((parsed, _paid(base, name, cli, data), name))
    return out


def unconnected(state: Discovered, data: dict | None = None, used: dict | None = None, *,
                now: float | None = None) -> list[dict]:
    """Найдено в каталогах, но hw-run не запускает: [{runtime, id, family, why}] по программам и id.
    used — id, которые уже запускают рецепты агентов, по программам. why: awaiting_probe (ждёт
    автоматической пробы), manual_probe (программа без режима без инструментов: нужна ручная
    проба `hw-run models --probe --agent X`), probe_failed, older_version (выбрана более новая),
    paid, known (реестру известна, рецептов агентов нет), new_family; family — семейство
    линейки или None для известных реестру и новых семейств. Старые версии известных семейств —
    не новость."""
    now = time.time() if now is None else now
    data = _read_data() if data is None else data
    used, lines, records = used or {}, _family_lines(data), _load()
    found = []
    for cli in sorted(state.payload["runtimes"]):
        catalog = state.catalog(cli, now)
        if catalog is None:
            continue
        for mid in sorted(catalog - set(used.get(cli, ()))):
            launch = mid.rpartition("/")[2] if cli == "pi" else mid
            parsed = parse_model_id(launch)
            same = next(((base, paid, name) for base, paid, name in lines.get(cli, ()) if parsed["reason"] is None and (
                parsed["line"] == base["line"] or _model_line(parsed["line"]) == _model_line(base["line"]))), None)
            if same is None:
                why = "known" if launch in records else "new_family"
            elif same[0]["line"] != parsed["line"]:
                why = "new_provider"
            elif parsed["version"] <= same[0]["version"]:
                continue
            elif same[1]:
                why = "paid"
            else:
                record = state.probe(cli, mid)
                if record is None:
                    why = "awaiting_probe" if cli in CONFINED_PROBE_RUNTIMES else "manual_probe"
                else:
                    why = "probe_failed" if record["status"] != PROBE_OK else "older_version"
            found.append({"runtime": cli, "id": mid, "family": same[2] if same else None, "why": why})
    return found


def expand_roster(data: dict) -> dict:
    """One materialized view for launch and score consumers (including legacy names)."""
    entries = [{**e, **({"hw_run": family_block(e["hw_run"])} if "hw_run" in e else {})}
               for e in data.get("models", [])]
    by_id = {e["id"]: e for e in entries}
    for alias, target in data.get("hw_run_aliases", {}).items():
        if alias == target:
            continue
        if target not in by_id or "hw_run" not in by_id[target]:
            raise RegistryError("invalid hw-run alias target")
        if alias in by_id:
            by_id[alias]["hw_run"] = by_id[target]["hw_run"]
        else:
            entries.append({**by_id[target], "id": alias})
    return {**data, "models": entries}


def _recipes(data: dict) -> list[tuple[str, str, dict]]:
    """[(семейство, программа, рецепт)] — все рецепты всех семейств, у opencode2 с вариантами
    скорости; для каждого — действующий блок и блоки ВСЕХ версий, которые реестр может
    поднять (прошедшие пробу кандидаты, откаченные включительно). Единственный разворот
    рецептов: по нему _load объявляет id реестру, а families_by_model относит id к семействам.
    Кандидаты нужны именно все (PR-4a, класс возврата ревью 3 «registry entry»): после
    отката действующей умолчанием связки становится запасная версия, и её id обязан быть
    заявлен реестру — иначе запуск отказывает «неизвестная модель», хотя версия работает."""
    out = []
    now = time.time()
    for name, family in data.get("families", {}).items():
        for cli in family.get("recipes", {}):
            speeds = [None, *family.get("speeds", [])] if cli == "opencode2" else [None]
            for speed in speeds:
                block = {"family": name, "cli": cli, "speed": speed}
                out.append((name, cli, family_block(block, data)))
                if block.get("speed"):
                    continue  # быстрый id — отдельная модель, подъёма нет
                state, _ = discovered(now=now)
                if state is None:
                    continue
                try:
                    base = _recipe(block, data)
                    out.extend((name, cli, candidate) for candidate in _lift_candidates(
                        base, name, cli, data, state, now, include_demoted=True))
                except (KeyError, TypeError, ValueError, IndexError, AttributeError, RegistryError):
                    continue  # тот же отказ, что у family_block: рецепт без подъёма
    return out


def recipe_ids(cli: str, key, spec) -> list[str]:
    """id, которые рецепт отправляет реестру за одну запись: id записи или ключ, у agy и
    cursor-agent — ещё id уровней (уровень входит в id модели)."""
    spec = spec or {}
    ids = [spec.get("id", key)]
    if cli in LEVELED_RUNTIMES:
        ids += list((spec.get("efforts") or {}).values())
    return ids


def _load() -> dict:
    return copy.deepcopy(_shared())


def _shared() -> dict:
    """Разбор без копии — не менять: внутри snapshot() он общий."""
    return _held("models", _read_models)


def _read_models() -> dict:
    path = registry_path()
    try:
        text = _registry_text()
        models = _parse(text)
        data = _safe_load(text)
        explicit = (data.get("models") or {}) if isinstance(data, dict) else {}
        families = (data.get("families") or {}) if isinstance(data, dict) else {}
        for _family, cli, block in _recipes(data):
            family_cfg = families.get(_family) or {}
            paid = cli in family_cfg.get("paid_runtimes", [])
            # route_only_runtimes наследуется от базовой записи семейства (ревью PR #934):
            # маршрут выделенных записей (напр. Gemini через pi) не расширяет программу CLI
            # и на версиях обзора.
            route_only = cli in (explicit.get(family_cfg.get("latest")) or {}).get("route_only_runtimes", [])
            for key, spec in block["models"].items():
                for mid in recipe_ids(cli, key, spec):
                    if mid not in models:
                        models[mid] = {"runtimes": [cli]}
                        if paid:
                            models[mid]["paid_runtimes"] = [cli]
                        if route_only:
                            models[mid]["route_only_runtimes"] = [cli]
                    elif cli not in models[mid]["runtimes"]:
                        # Existing explicit records retain their runtime and money guards.
                        if mid not in explicit:
                            models[mid]["runtimes"].append(cli)
                            if paid:
                                models[mid].setdefault("paid_runtimes", []).append(cli)
                            if route_only:
                                models[mid].setdefault("route_only_runtimes", []).append(cli)
        return models
    except OSError as exc:
        raise RegistryError(f"реестр {path} не читается: {exc.strerror or type(exc).__name__}") from exc


def _kin(name: str, families: dict) -> set[str]:
    """Само семейство и те, чьими моделями оно работает внутри (uses: оркестратор в одном ходу
    пишет код другой моделью), транзитивно. Неизвестное имя в uses — RegistryError."""
    kin, queue = set(), [name]
    while queue:
        current = queue.pop()
        if current in kin:
            continue
        kin.add(current)
        for other in (families.get(current) or {}).get("uses") or []:
            if other not in families:
                raise RegistryError(f"families.{current}.uses: неизвестное семейство {other}")
            queue.append(other)
    return kin


def families_by_model(data: dict | None = None) -> dict[str, frozenset[str]]:
    """id модели → семейства, которым его дают рецепты: ключ, id записи, у agy/cursor-agent id
    уровней, у opencode2 варианты скорости — тот же разворот (_recipes), каким _load объявляет id
    реестру. Модель в двух рецептах принадлежит обоим семействам. Семейство приносит и семейства
    из uses. Id вне рецептов (явная запись models без семейства) в индексе нет: family_of_model
    даёт пусто, и вызывающий отказывает с причиной."""
    data = _read_data() if data is None else data
    families = data.get("families") or {}
    kin = {name: _kin(name, families) for name in families}
    index: dict[str, set[str]] = {}
    for name, cli, block in _recipes(data):
        for key, spec in block["models"].items():
            for mid in recipe_ids(cli, key, spec):
                index.setdefault(mid, set()).update(kin[name])
    return {mid: frozenset(names) for mid, names in index.items()}


def family_of_model(model_id, index: dict | None = None) -> frozenset[str]:
    """Семейства модели по реестру — единственный способ узнать семейство (hw-run: независимость
    ревьюера, ADR 0002). Неизвестная модель (вне рецептов, токен усилия, не строка) — пусто:
    вызывающий отказывает с причиной. index — families_by_model(), чтобы не разворачивать рецепты
    на каждом запросе."""
    if not isinstance(model_id, str):
        return frozenset()
    return (families_by_model() if index is None else index).get(model_id, frozenset())


def vendor_families(data: dict | None = None) -> frozenset[str]:
    """Множество вендорских семейств, объявленных в families.*.vendor реестра."""
    data = _read_data() if data is None else data
    families = data.get("families") or {}
    return frozenset(
        str(block["vendor"])
        for block in families.values()
        if isinstance(block, dict) and isinstance(block.get("vendor"), str) and block["vendor"]
    )


def vendor_families_by_model(data: dict | None = None) -> dict[str, frozenset[str]]:
    """id модели → семейства вендора по полю families.<name>.vendor (иначе имя семейства) и uses.

    An exact cursor_display name on a model record (a string or a list of strings) is an
    additional key for that same id. The whole string must match; a prefix, a "(current)"
    suffix or a different case is a different key."""
    data = _read_data() if data is None else data
    families = data.get("families") or {}
    by_family = families_by_model(data)
    out: dict[str, frozenset[str]] = {}
    for mid, fams in by_family.items():
        vendors = {str((families.get(name) or {}).get("vendor") or name) for name in fams}
        out[mid] = frozenset(vendors)
    for mid, entry in (data.get("models") or {}).items():
        shown = entry.get("cursor_display") if isinstance(entry, dict) else None
        names = [shown] if isinstance(shown, str) else (shown if isinstance(shown, list) else [])
        for name in names:
            if isinstance(name, str) and name and name not in out and mid in out:
                out[name] = out[mid]
    return out


def vendor_of_model(model_id, index: dict | None = None) -> frozenset[str]:
    """Семейства вендора модели по реестру (по умолчанию через vendor_families_by_model)."""
    if not isinstance(model_id, str):
        return frozenset()
    return (vendor_families_by_model() if index is None else index).get(model_id, frozenset())


def find(model_id: str) -> dict | None:
    return copy.deepcopy(_shared().get(model_id))


def status(model_id: str) -> tuple[str, str | None]:
    entry = find(model_id)
    if entry is None:
        return "unknown", None
    if entry.get("status", "enabled") == "disabled":
        return "disabled", entry.get("disabled_reason")
    return "enabled", None


def runtimes(model_id: str) -> list[str]:
    entry = find(model_id)
    return list(entry["runtimes"]) if entry else []


def auto_pick(model_id: str) -> bool:
    entry = find(model_id)
    return True if entry is None else entry.get("auto_pick", True) is not False


def _tool() -> str:
    return f"python3 {Path(__file__).resolve()}"


def _looks_secret(value: str) -> bool:
    low = value.lower()
    if low.startswith(_SECRET_PREFIXES):
        return True
    # a long mixed-case alphanumeric run with digits is a token, not a model id
    return (len(value) >= 32 and re.search(r"\d", value) is not None
            and re.search(r"[a-z]", value) is not None and re.search(r"[A-Z]", value) is not None)


def _shown(model_id: str) -> str:
    """Значение попадает в текст отказа только если похоже на id и не похоже на токен:
    опечатка в аргументе может быть вставленным секретом."""
    ok = (isinstance(model_id, str) and _PLAIN_ID.fullmatch(model_id) is not None
          and len(model_id) <= 96 and not _looks_secret(model_id))
    return model_id if ok else _MASK


def _hint_id(shown: str) -> str:
    return "<id>" if shown == _MASK else shown


def money_refusal(model_id: str, entry: dict | None, allow_paid: bool = False,
                  runtime: str | None = None) -> str | None:
    """Деньги: openrouter не зовём никогда (владелец 21.09); платная запись (cost: paid) — только
    с явным разрешением вызывающего (в hw-run его нет)."""
    if isinstance(model_id, str) and "openrouter" in model_id.lower().split("/")[0]:
        return f"модель {_shown(model_id)} запрещена: платный маршрут openrouter (деньги, владелец 21.09)"
    if entry and not allow_paid and (entry.get("cost") == "paid" or
            (entry.get("paid_runtimes") and (runtime is None or runtime in entry["paid_runtimes"]))):
        return (f"модель {_shown(model_id)} платная (cost: paid в реестре): "
                f"нужно явное разрешение «платно разрешено»")
    return None


def check(model_id: str, runtime: str | None = None, allow_paid: bool = False) -> None:
    """Молча, если модель известна, включена и заявлена для runtime; иначе ModelRefused."""
    shown = _shown(model_id)
    hint = _hint_id(shown)
    paid = money_refusal(model_id, find(model_id), allow_paid, runtime)
    if paid:
        raise ModelRefused("paid", paid)
    state, reason = status(model_id)
    if state == "unknown":
        rt = runtime or "<runtime>"
        raise ModelRefused(
            "unknown",
            f"неизвестная модель {shown}: не запускаю. Добавить: {_tool()} --add {hint} --runtimes {rt}",
        )
    if state == "disabled":
        raise ModelRefused(
            "disabled", f"модель {shown} выключена: {reason}. Включить: {_tool()} --enable {hint}"
        )
    declared = runtimes(model_id)
    if runtime is not None and runtime not in declared:
        raise ModelRefused(
            "runtime",
            f"модель {shown} не заявлена для {runtime}; заявлено: {declared}. "
            f"Добавить: {_tool()} --add {hint} --runtimes {runtime}",
        )


# --- запись: правим только блок одной записи, остальной текст (комментарии, порядок) цел -------

def _key(model_id: str) -> str:
    return model_id if _PLAIN_ID.fullmatch(model_id) else json.dumps(model_id, ensure_ascii=False)


def _scalar(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _block(model_id: str, entry: dict) -> list[str]:
    lines = [f"  {_key(model_id)}:\n"]
    fields = [f for f in _FIELD_ORDER if f in entry] + [f for f in entry if f not in _FIELD_ORDER]
    for field in fields:
        value = entry[field]
        if value is None:
            continue
        if field == "status":
            lines.append(f"    status: {value}\n")
        elif isinstance(value, list):
            items = ", ".join(str(v) if _PLAIN_ID.fullmatch(str(v)) else _scalar(v) for v in value)
            lines.append(f"    {field}: [{items}]\n")
        else:
            lines.append(f"    {field}: {_scalar(value)}\n")
    return lines


def _write(text: str) -> None:
    _parse(text)  # нераспознаваемый реестр не пишем
    path = registry_path()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def _locked():
    """Один писатель за раз: чтение, правка и запись реестра идут под flock на отдельном файле
    (сам реестр подменяется через rename, его inode для замка не годится)."""
    path = registry_path()
    fd = os.open(path.parent / f".{path.name}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _put(model_id: str, entry: dict) -> None:
    """Заменяет блок одной записи. Границы записи - по отступу: комментарии и пустые строки внутри
    остаются (переезжают под новый блок), хвостовые комментарии принадлежат следующей записи."""
    path = registry_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RegistryError(f"реестр {path} не читается: {exc.strerror or type(exc).__name__}") from exc
    _parse(text)
    lines = text.splitlines(keepends=True)
    models_start = next(i for i, line in enumerate(lines) if re.match(r"^models\s*:", line))
    models_end = next((i for i in range(models_start + 1, len(lines))
                       if lines[i].strip() and not lines[i].lstrip().startswith("#")
                       and _indent(lines[i]) == 0), len(lines))
    key = re.escape(model_id)
    head = re.compile(rf"^  (?:{key}|\"{key}\"|'{key}')\s*:\s*(?:#.*)?$")
    start = next((i for i in range(models_start + 1, models_end)
                  if head.match(lines[i].rstrip("\n"))), None)
    block = _block(model_id, entry)
    if start is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines[models_end:models_end] = block
    else:
        last = start  # последняя содержательная строка записи
        for i in range(start + 1, len(lines)):
            stripped = lines[i].strip()
            if not stripped or stripped.startswith("#"):
                continue
            if _indent(lines[i]) >= 4:
                last = i
            else:
                break
        inner = [l for l in lines[start + 1:last + 1] if l.strip().startswith("#")]
        lines[start:last + 1] = block + inner
    new_text = "".join(lines)
    if _parse(new_text).get(model_id) != _parse(_entry_text(block)).get(model_id):
        raise RegistryError(f"запись {_shown(model_id)} не легла как задумано, реестр не тронут")
    _write(new_text)


def _entry_text(block: list[str]) -> str:
    return "models:\n" + "".join(block)


def add(model_id: str, rts: list[str], min_version: int | None = None, role: str | None = None) -> None:
    if _shown(model_id) == _MASK:
        raise RegistryError("id не похож на имя модели (или похож на токен): не записываю")
    with _locked():
        entry = dict(find(model_id) or {})
        entry["runtimes"] = list(dict.fromkeys([*entry.get("runtimes", []), *rts]))
        if min_version is not None:
            entry["min_version"] = min_version
        if role:
            entry["roles"] = list(dict.fromkeys([*entry.get("roles", []), role]))
        _put(model_id, entry)


def set_enabled(model_id: str, enabled: bool, reason: str | None = None) -> None:
    if not enabled and not (reason and reason.strip()):
        raise RegistryError("--disable требует --reason")
    with _locked():
        entry = find(model_id)
        if entry is None:
            raise RegistryError(f"нет записи {_shown(model_id)}")
        entry = dict(entry)
        if enabled:
            entry["status"] = "enabled"
            entry.pop("disabled_reason", None)
        else:
            entry["status"], entry["disabled_reason"] = "disabled", reason.strip()
        _put(model_id, entry)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="канонический реестр моделей (models.yaml)")
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--list", action="store_true")
    grp.add_argument("--add", metavar="ID")
    grp.add_argument("--enable", metavar="ID")
    grp.add_argument("--disable", metavar="ID")
    grp.add_argument("--check", metavar="ID")
    ap.add_argument("--runtimes")
    ap.add_argument("--min-version", type=int)
    ap.add_argument("--role")
    ap.add_argument("--reason")
    ap.add_argument("--runtime")
    a = ap.parse_args(argv)
    try:
        if a.list:
            for mid, e in _load().items():
                print(f"{mid}\t{e.get('status', 'enabled')}\t{','.join(e['runtimes'])}"
                      f"\tauto_pick={e.get('auto_pick', True)}")
        elif a.add:
            if not a.runtimes:
                raise RegistryError("--add требует --runtimes")
            add(a.add, [r.strip() for r in a.runtimes.split(",") if r.strip()], a.min_version, a.role)
        elif a.enable:
            set_enabled(a.enable, True)
        elif a.disable:
            set_enabled(a.disable, False, a.reason)
        else:
            check(a.check, a.runtime)
    except ModelRefused as exc:
        print(exc.message)
        return 2
    except RegistryError as exc:
        print(f"отказ: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
