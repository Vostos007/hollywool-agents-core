"""Сравнение моделей по переданным каталогам и файл состояния."""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from check_roster_live import COMMANDS, ID, ROOT, model_registry
# Грамматика id, разбор версии и безопасное чтение JSON живут в реестре: их же читает обзор моделей.
from model_registry import (  # noqa: F401 — имена этого модуля остаются прежними для читателей
    BOUNDED_VERSION, LINE_MARK, MODEL_ID_MAX_CHARS, SPEED_EFFORT_TAILS, VERSION_PART,
    default_catalog_id as _default_catalog_id, parse_model_id, version_key, _read_json,
)

CATALOG_NAMES = (*COMMANDS, "codex")
CODEX_CACHE_MAX_BYTES = 4 * 1024 * 1024
CODEX_CACHE_MAX_DEPTH = 64
CODEX_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
STALE_MAX_AGE_S = 3 * 86400
STATE_MAX_BYTES = 4 * 1024 * 1024


def roster_entries() -> list[dict]:
    models = yaml.safe_load((ROOT / "roster.yaml").read_text(encoding="utf-8"))["models"]
    return [entry for entry in models if "hw_run" in entry or "launch" in entry]


def _check_cache_depth(data, left: int = CODEX_CACHE_MAX_DEPTH) -> None:
    if isinstance(data, (dict, list)):
        if left == 0:
            raise RecursionError
        for item in data.values() if isinstance(data, dict) else data:
            _check_cache_depth(item, left - 1)


def _codex_version(value) -> bool:
    return isinstance(value, str) and bool(CODEX_VERSION.fullmatch(value))


def _cache_identity(data) -> tuple[datetime, str]:
    if not isinstance(data, dict):
        raise ValueError("cache_shape_invalid")
    fetched, client = data.get("fetched_at"), data.get("client_version")
    if not isinstance(fetched, str) or not _codex_version(client):
        raise ValueError("cache_metadata_invalid")
    stamp = datetime.fromisoformat(fetched.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("cache_date_invalid")
    return stamp, client


def _cache_slugs(models) -> set[str]:
    if not isinstance(models, list) or not models:
        raise ValueError("cache_models_invalid")
    slugs = set()
    for model in models:
        slug = model.get("slug") if isinstance(model, dict) else None
        if not isinstance(slug, str) or not ID.fullmatch(slug):
            raise ValueError("cache_models_invalid")
        slugs.add(slug)
    return slugs


def read_codex_cache(path, installed_version: str | None, *, now: float | None = None) -> tuple[set[str] | None, dict]:
    """Читает указанный файл; версия программы передаётся вызывающим.
    Невалидный/старый кэш — непрочитанный каталог, не доказательство свежести."""
    meta: dict = {"fetched_at": None, "client_version": None, "installed_version": installed_version}
    try:
        data = _read_json(path, CODEX_CACHE_MAX_BYTES)
        _check_cache_depth(data)
        stamp, client = _cache_identity(data)
        normalized = stamp.isoformat()
        if data["fetched_at"].endswith("Z"):
            normalized = normalized.removesuffix("+00:00") + "Z"
        meta.update(fetched_at=normalized, client_version=client)
        age = (time.time() if now is None else now) - stamp.timestamp()
        if not math.isfinite(age) or age < -300:
            raise ValueError("cache_date_invalid")
        if age > STALE_MAX_AGE_S:
            return None, {**meta, "reason": "cache_date_expired"}
        slugs = _cache_slugs(data.get("models"))
        if installed_version is None:
            return None, {**meta, "reason": "codex_version_unread"}
        if client != installed_version:
            return None, {**meta, "reason": "cache_client_mismatch"}
        return slugs, meta
    except (OSError, ValueError, OverflowError, RecursionError) as exc:
        # Не выводим текст ошибок/содержимое кэша, только тип отказа.
        return None, {**meta, "reason": type(exc).__name__}


def _triple_row(cli: str, provider: str, mid: str, catalogs: dict[str, set[str]]) -> dict:
    """Один id по умолчанию против каталога программы."""
    row = {"cli": cli, "provider": provider, "id": mid, "state": "unknown", "reason": None,
           "version": None, "newer": None, "newer_ids": []}
    catalog = catalogs.get(cli)
    if catalog is None:
        row["reason"] = "catalog_unread"
        return row
    if mid not in catalog:
        row["reason"] = "id_missing"
        return row
    parsed = parse_model_id(mid)
    row["version"] = parsed["version_text"]
    if parsed["reason"] == "unversioned":
        row["state"] = "unversioned"
        return row
    if parsed["reason"] is not None:
        row["reason"] = parsed["reason"]
        return row
    newer = _newer_candidates(catalog, parsed)
    if newer is None:
        row["reason"] = "ambiguous_version"
        return row
    if not newer:
        row["state"] = "current"
        return row
    newer.sort()
    row["state"] = "newer"
    row["newer"] = newer[-1][2]
    row["newer_ids"] = [{"id": mid2, "version": text} for _, mid2, text in newer]
    return row


def _newer_candidates(catalog: set[str], parsed: dict) -> list[tuple[tuple[int, ...], str, str]] | None:
    newer = []
    for other in catalog:
        candidate = parse_model_id(other)
        if candidate["line"] != parsed["line"]:
            continue
        if candidate["version"] is None:
            return None
        if candidate["version"] > parsed["version"]:
            newer.append((candidate["version"], other, candidate["version_text"]))
    return newer


def _version_text(rows: list[dict], key: tuple[int, ...]) -> str | None:
    for row in rows:
        for item in row["newer_ids"]:
            if version_key(item["version"]) == key:
                return item["version"]
    return None


def _family_status(unknown, unversioned, newer_rows, current_rows) -> str:
    if unknown or (unversioned and (newer_rows or current_rows)):
        return "unknown"
    if unversioned:
        return "unversioned"
    if newer_rows:
        return "partial" if current_rows else "stale"
    return "fresh" if current_rows else "unknown"


def _family_newer(status: str, rows: list[dict]) -> tuple[str | None, dict]:
    if status not in ("stale", "partial"):
        return None, {}
    keys = [{version_key(item["version"]) for item in r["newer_ids"]} for r in rows]
    shared = set.intersection(*keys) if status == "stale" else set.union(*keys)
    if shared:
        return _version_text(rows, max(shared)), {}
    by_cli: dict[str, set[str]] = {}
    for row in rows:
        by_cli.setdefault(row["cli"], set()).add(row["newer"])
    return None, {cli: sorted(versions, key=lambda v: (version_key(v), v))
                  for cli, versions in sorted(by_cli.items())}


def _family_row(family: str, rows: list[dict]) -> dict:
    by_state: dict[str, list[dict]] = {s: [] for s in ("unknown", "unversioned", "current", "newer")}
    for row in rows:
        by_state[row["state"]].append(row)
    unknown = [{"cli": r["cli"], "reason": r["reason"]} for r in by_state["unknown"]]
    current_rows, newer_rows = by_state["current"], by_state["newer"]
    unversioned = _programs(by_state["unversioned"])
    status = _family_status(unknown, unversioned, newer_rows, current_rows)
    newer, per_cli = _family_newer(status, newer_rows)
    providers: dict[str, set[str]] = {}
    if status == "partial":
        for row in rows:
            providers.setdefault(row["cli"], set()).add(row["provider"])
    return {
        "family": family,
        "status": status,
        "recorded": sorted({r["version"] for r in current_rows + newer_rows}),
        "newer": newer,
        "newer_by_cli": per_cli,
        "with_newer": _programs(newer_rows, providers),
        "without_newer": _programs(current_rows, providers),
        "unknown": unknown,
        "unversioned": unversioned,
        "rows": rows,
    }


def _programs(rows: list[dict], providers: dict[str, set[str]] | None = None) -> list[str]:
    split = {cli for cli, names in (providers or {}).items() if len(names) > 1}
    return sorted({f"{row['cli']}/{_label(row['provider'])}" if row["cli"] in split else row["cli"]
                   for row in rows})


def _label(text: str) -> str:
    """Имя провайдера в сводке: только безопасные знаки, иначе «?» (не ломать строки блока)."""
    return text if re.fullmatch(r"[A-Za-z0-9._/:+-]{1,64}", text or "") else "?"


def hw_run_catalog_id(entry: dict, block: dict) -> dict | None:
    """Программа и id, которые hw-run запустил бы для агента по умолчанию, — той же
    функцией разрешения, что и при запуске (без запуска; fast_ok=True — варианты
    скорости тоже сравниваются). None — hw-run откажет в запуске."""
    import hw_run  # тот же каталог; импорт при вызове, чтобы чтение отчёта его не тянуло
    try:
        plan = hw_run._resolve_plan(entry["id"], fast_ok=True)  # быстрый режим: сравнение, не запуск
    except hw_run.HwRunError:
        return None
    resolved = plan["resolved_model_id"]
    mid = f"{plan['provider']}/{resolved}" if plan["cli"] == "pi" else resolved
    return {"cli": plan["cli"], "provider": plan["provider"], "id": mid}


def stale_report(entries, catalogs, *, admitted_id=None) -> list[dict]:
    """В каждом семействе сравниваются все разные id по умолчанию из roster.
    Агент, которому hw-run откажет в запуске, не сравнивается (launch_refused);
    у допущенного id должен совпасть с тем, что запустит hw-run."""
    defaults: set[tuple[str, str, str, str]] = set()
    refused: set[tuple[str, str, str]] = set()
    admitted_id = admitted_id or hw_run_catalog_id
    registry = None
    for entry in entries:
        raw = entry.get("hw_run", {})
        if not isinstance(raw, dict):
            raise ValueError("invalid hw_run block")
        if "family" not in raw:
            continue  # старый инлайн-блок без семейства: устаревание не определено
        if registry is None:
            registry = yaml.safe_load((ROOT / "models.yaml").read_text(encoding="utf-8"))
            if not isinstance(registry, dict):
                raise ValueError("invalid model registry")
        try:
            block = model_registry.family_block(raw, registry)
        except (model_registry.RegistryError, ValueError, TypeError, KeyError):
            block = None  # рецепт не раскрывается: решает разрешение hw-run (отказ — строка, не сбой)
        source = block or raw
        if source.get("cli") == "hermes":
            continue  # каталога у программы нет: модели и цены названы в roster, сравнивать не с чем
        provider = source.get("provider")
        provider = provider if isinstance(provider, str) else ""
        cli = source.get("cli") if isinstance(source.get("cli"), str) else ""
        launched = admitted_id(entry, block)
        if launched is None:
            refused.add((raw["family"], cli, provider))
            continue
        # hw_run читает свой roster (HW_RUN_ROSTER): программа, провайдер pi и id обязаны совпасть
        # с записью, иначе сравнивали бы не тот каталог или не ту пару — отчёт не составляется
        if (block is None or launched.get("cli") != block["cli"]
                or launched.get("id") != _default_catalog_id(block)
                or (block["cli"] == "pi" and launched.get("provider") != provider)):
            raise ValueError("default differs from hw-run resolution")
        defaults.add((raw["family"], block["cli"], provider, launched["id"]))
    by_family: dict[str, list[dict]] = {}
    for family, cli, provider, mid in sorted(defaults):
        by_family.setdefault(family, []).append(_triple_row(cli, provider, mid, catalogs))
    for family, cli, provider in sorted(refused):
        by_family.setdefault(family, []).append(
            {"cli": cli, "provider": provider, "id": "", "state": "unknown", "reason": "launch_refused",
             "version": None, "newer": None, "newer_ids": []})
    return [_family_row(family, by_family[family]) for family in sorted(by_family)]


def _launch_fields(launch) -> tuple[str, str, str, str | None]:
    """Строка запуска — только данные. Ничего не выполняем и не угадываем модель."""
    try:
        argv = shlex.split(launch) if isinstance(launch, str) else []
    except ValueError:
        return "", "", "", "launch_unparsed"
    if not argv:
        return "", "", "", "launch_unparsed"
    cli = argv[0]
    fields, reason = _launch_options(argv[1:])
    model = fields.get("model", "")
    provider = fields.get("provider", "") if cli == "pi" else ""
    if cli not in CATALOG_NAMES:
        reason = "program_unrecognized"
    elif reason is None:
        reason = _missing_launch_option(cli, provider, model)
    return cli, provider, model, reason


def _missing_launch_option(cli: str, provider: str, model: str) -> str | None:
    if not model:
        return "model_missing"
    if cli == "pi" and not provider:
        return "provider_missing"
    return None


def _launch_options(args: list[str]) -> tuple[dict[str, str], str | None]:
    fields: dict[str, str] = {}
    tokens = iter(args)
    for token in tokens:
        if token == "--":
            break
        flag, equals, value = token.partition("=")
        key = {"--model": "model", "-m": "model", "--provider": "provider"}.get(flag)
        if key is None:
            continue
        if not equals:
            value = next(tokens, "")
        if not value or value.startswith("-"):
            return {}, key + "_missing"
        if key in fields or not ID.fullmatch(value):
            return {}, "launch_unparsed"
        fields[key] = value
    return fields, None


def _lane_row(row: dict, metadata: dict) -> dict:
    status = {"newer": "stale", "current": "fresh"}.get(row["state"], "unknown")
    lane = {"lane": row["lane"], "cli": row["cli"], "status": status, "reason": row["reason"],
            "recorded": row["version"], "newer": row["newer"], "comparison": row}
    if row["reason"] == "catalog_unread":
        reason = metadata.get(row["cli"], {}).get("reason")
        if isinstance(reason, str):
            lane["catalog_reason"] = reason
    return lane


def lane_report(entries, catalogs, *, catalog_metadata=None) -> list[dict]:
    rows = []
    for entry in entries:
        if "launch" not in entry:
            continue  # Нет строки запуска — не полоса в этом отчёте.
        cli, provider, model, reason = _launch_fields(entry["launch"])
        mid = provider + "/" + model if cli == "pi" else model
        parsed = parse_model_id(mid) if reason is None else None
        if parsed is not None and parsed["reason"] is None:
            row = _triple_row(cli, provider, mid, catalogs)
            row["version"] = parsed["version_text"]
        else:
            row = {"cli": cli, "provider": provider, "id": mid, "state": "unknown",
                   "reason": parsed["reason"] if parsed is not None else reason,
                   "version": None, "newer": None, "newer_ids": []}
        rows.append(_lane_row({"lane": entry["id"], **row}, catalog_metadata or {}))
    return rows


def stale_state_payload(report, *, lanes=(), catalog_metadata=None,
                        error=None, now: float | None = None) -> dict:
    moment = time.time() if now is None else now
    return {
        "checked_at": datetime.fromtimestamp(moment, timezone.utc).isoformat(),
        "checked_at_epoch": moment,
        "error": error,
        "families": [{"family": family["family"], "rows": family["rows"]} for family in report],
        "lanes": [lane["comparison"] for lane in lanes],
        "catalog_metadata": catalog_metadata or {},
    }


def _write_private_json(target: Path, raw: bytes) -> None:
    """Атомарная запись состояния: временный файл в том же каталоге, fsync, os.replace, 0600."""
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix="." + target.name + ".", dir=target.parent)
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)  # fdopen не принял дескриптор — закрыть самим
            raise
        with handle:
            os.fchmod(handle.fileno(), 0o600)  # mkstemp просит 0600, но umask может снять биты владельца
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def write_stale_json(path, report, **kwargs) -> dict:
    payload = stale_state_payload(report, **kwargs)
    _validate_state(payload)
    raw = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
    if len(raw) > STATE_MAX_BYTES:
        raise ValueError("state_too_large")
    _write_private_json(Path(path), raw)
    return payload


def _text(value) -> bool:
    return isinstance(value, str) and value.isprintable() and bool(value.strip())


def _version(value) -> bool:
    return isinstance(value, str) and bool(BOUNDED_VERSION.fullmatch(value))


def _valid_candidate(item) -> bool:
    return isinstance(item, dict) and _text(item.get("id")) and _version(item.get("version"))


def _valid_newer_ids(version, newer, ids) -> bool:
    if not (_version(version) and _version(newer) and isinstance(ids, list) and ids):
        return False
    if not all(map(_valid_candidate, ids)):
        return False
    keys = [version_key(item["version"]) for item in ids]
    return version_key(version) < min(keys) and max(keys) == version_key(newer)


def _comparison_shape(row) -> bool:
    return (isinstance(row, dict)
            and all(isinstance(row.get(k), str) for k in ("cli", "provider", "id"))
            and {"state", "reason", "version", "newer", "newer_ids"} <= row.keys()
            and (not row["cli"] or row["cli"].isprintable()))


def _valid_comparison(row) -> bool:
    if not _comparison_shape(row):
        return False
    if row["state"] == "unknown":
        return (_no_newer(row) and _text(row["reason"])
                and (row["version"] is None or _version(row["version"])))
    if row["reason"] is not None or not _text(row["cli"]) or not _text(row["id"]):
        return False
    return _valid_known_comparison(row)


def _no_newer(row: dict) -> bool:
    return row["newer"] is None and row["newer_ids"] == []


def _valid_known_comparison(row: dict) -> bool:
    state, version = row["state"], row["version"]
    if state == "newer":
        return _valid_newer_ids(version, row["newer"], row["newer_ids"])
    return _no_newer(row) and ((state == "current" and _version(version))
                               or (state == "unversioned" and version is None))


def _valid_family_rows(family) -> bool:
    return (isinstance(family, dict) and _text(family.get("family"))
            and isinstance(family.get("rows"), list)
            and all(_valid_comparison(row) for row in family["rows"]))


def read_state(path) -> dict:
    """Прочитать метаданные и строки сравнения, не доверяя готовым сводкам."""
    data = _read_json(path, STATE_MAX_BYTES)
    _validate_state(data)
    return data


def _valid_lane_row(row) -> bool:
    return _valid_comparison(row) and _text(row.get("lane"))


def _valid_named_records(records, key, valid_record) -> bool:
    return (isinstance(records, list) and all(map(valid_record, records))
            and len({record[key] for record in records}) == len(records))


def _validate_state(data) -> None:
    if not isinstance(data, dict) or not _valid_checked_time(data.get("checked_at"), data.get("checked_at_epoch")):
        raise ValueError("state_time_invalid")
    if not _valid_named_records(data.get("families"), "family", _valid_family_rows):
        raise ValueError("family_rows_invalid")
    if not _valid_named_records(data.get("lanes"), "lane", _valid_lane_row):
        raise ValueError("lane_rows_invalid")
    if not _valid_metadata(data.get("catalog_metadata")):
        raise ValueError("catalog_metadata_invalid")
    if "error" not in data or not _valid_error(data["error"]):
        raise ValueError("state_error_invalid")


def _string_keys(value) -> bool:
    """Все ключи словарей на любой глубине — строки: иначе json.dumps даст дубль ключа."""
    if isinstance(value, dict):
        return all(isinstance(key, str) and _string_keys(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return all(_string_keys(item) for item in value)
    return True


def _valid_metadata(metadata) -> bool:
    return isinstance(metadata, dict) and _string_keys(metadata) and all(
        isinstance(meta, dict) and ("reason" not in meta or _text(meta["reason"])) for meta in metadata.values()
    )


def _valid_error(error) -> bool:
    return error is None or (isinstance(error, dict) and _string_keys(error) and _text(error.get("type")))


def _valid_checked_time(checked_at, epoch) -> bool:
    if not isinstance(checked_at, str) or type(epoch) not in (float, int):
        return False
    # Check the numeric bounds before converting a potentially huge integer to float.
    if not 0 <= epoch <= time.time() + 300:
        return False
    try:
        stamp = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
        return stamp.tzinfo is not None and abs(stamp.timestamp() - epoch) <= 1
    except (OSError, ValueError, OverflowError):
        return False


def _unread_catalog_text(cli: str, reason: str | None, metadata: dict) -> str:
    if reason == "cache_client_mismatch":
        text = "список записан другой версией программы"
        client, installed = metadata.get("client_version"), metadata.get("installed_version")
        if _codex_version(client) and _codex_version(installed):
            text += f": кэш {client}, установлена {installed}"
    else:
        text = {"codex_version_unread": "версия программы не прочитана",
                "cache_date_expired": "список старше 3 суток"}.get(reason, reason)
    return f"{cli} ({text})" if text else cli


NONCOMPARABLE = ("нет номера версии, неоднозначная версия, строка запуска без модели, "
                 "незнакомая программа или hw-run откажет в запуске")
DETAILS = "подробно: docs/HW_RUN_MODELS.md"


def _unknown_records(families: list[dict], lanes: list[dict]) -> list[tuple[str, list[dict]]]:
    records = [(f"семейство {f['family']}",
                f["unknown"] or [{"reason": "unversioned" if f["unversioned"] else "unspecified"}])
               for f in families if f["status"] in ("unknown", "unversioned")]
    return records + [(f"полоса {lane['lane']}", [lane]) for lane in lanes if lane["status"] == "unknown"]


def _unread_catalogs(problems: list[dict], metadata: dict) -> set[str]:
    lines = set()
    for item in problems:
        if item["reason"] == "catalog_unread":
            cli = item["cli"] or "?"
            meta = metadata.get(cli, {})
            lines.add(_unread_catalog_text(cli, meta.get("reason"), meta))
    return lines


def _unknown_lines(families: list[dict], lanes: list[dict], metadata: dict) -> tuple[list[str], int]:
    unread: set[str] = set()
    undetermined: set[str] = set()
    permanent = 0
    permanent_reasons = {"ambiguous_version", "unversioned", "program_unrecognized",
                         "model_missing", "provider_missing", "launch_unparsed", "launch_refused"}
    for name, problems in _unknown_records(families, lanes):
        # Одна запись — одна категория; незнакомая причина не прячется за известной.
        reasons = {item["reason"] for item in problems}
        if reasons - permanent_reasons - {"catalog_unread"}:
            undetermined.add(name)
        elif "catalog_unread" in reasons:
            unread.update(_unread_catalogs(problems, metadata))
        else:
            permanent += 1
    lines = []
    if unread:
        lines.append(f"каталоги не прочитаны: {', '.join(sorted(unread))} — устаревание не определено")
    if undetermined:
        lines.append(f"статус не определён: {', '.join(sorted(undetermined))} ({DETAILS})")
    return lines, permanent


def _newer_text(family: dict) -> str:
    return family["newer"] or "; ".join(
        f"{cli}: {', '.join(versions)}" for cli, versions in sorted(family["newer_by_cli"].items()))


def stale_unread_line(reason: str) -> str:
    return f"модели: проверка устаревания не прочитана ({reason})"


def block_lines(path, now: float | None = None) -> list[str]:
    try:
        return _block_lines(path, now)
    except Exception:
        return [stale_unread_line("сбой блока")]


def _block_lines(path, now: float | None) -> list[str]:
    try:
        data = read_state(path)
    except FileNotFoundError:
        return [stale_unread_line("нет файла")]
    except OSError:
        return [stale_unread_line("ошибка чтения")]
    except (ValueError, RecursionError):
        return [stale_unread_line("неверный формат")]
    return _dated_block_lines(data, now)


def _dated_block_lines(data: dict, now: float | None) -> list[str]:
    epoch = data["checked_at_epoch"]
    day = datetime.fromtimestamp(epoch, timezone.utc).date().isoformat()
    prefix = f"модели (проверка {day}): "
    try:
        age = (time.time() if now is None else now) - epoch
        if not math.isfinite(age) or age < -300:
            raise ValueError("invalid report age")
        if age > STALE_MAX_AGE_S:
            return [stale_unread_line(f"последний отчёт {day}, старше трёх суток")]
        if data["error"] is not None:
            return [f"{prefix}отчёт не составлен ({data['error']['type']})"]
        return [prefix + line for line in _render_stale_block(data)]
    except Exception:
        return [prefix + "отчёт не прочитан (сбой блока)"]


def _newer_lines(families: list[dict], lanes: list[dict]) -> list[str]:
    lines = []
    for family in families:
        if family["status"] in ("stale", "partial"):
            recorded = ", ".join(family["recorded"])
            where = ", ".join(family["with_newer"])
            missing = ", ".join(family["without_newer"])
            programs = f"есть: {where}; нет: {missing}" if missing else where
            lines.append(f"устарело — семейство {family['family']} {recorded} → {_newer_text(family)} ({programs}); "
                         f"смена latest: docs/HW_RUN_MODELS.md")
    for lane in lanes:
        if lane["status"] == "stale":
            lines.append(f"устарело — полоса {lane['lane']} ({lane['cli']}) {lane['recorded']} → {lane['newer']}")
    return lines


def _render_stale_block(data: dict) -> list[str]:
    metadata = data["catalog_metadata"]
    families = [_family_row(f["family"], f["rows"]) for f in data["families"]]
    lanes = [_lane_row(row, metadata) for row in data["lanes"]]
    lines = _newer_lines(families, lanes)
    problems, permanent = _unknown_lines(families, lanes, metadata)
    if not lines:
        compared = sum(row["status"] == "fresh" for row in families + lanes)
        count = len(families) + len(lanes) - compared
        reasons = "причины ниже" if problems else NONCOMPARABLE
        if not compared:
            return [f"сравнить нечего: не сравниваются {count} записей ({reasons}; {DETAILS})", *problems]
        if problems:
            return [f"сравнено: {compared}; не сравниваются: {count} ({reasons})", *problems]
        return [f"устаревших не найдено среди {compared} сравнённых; не сравниваются: {count} ({reasons})"]
    if permanent:
        problems.append(f"не сравниваются: {permanent} записей ({NONCOMPARABLE}; {DETAILS})")
    return lines + problems
