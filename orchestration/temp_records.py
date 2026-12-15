#!/usr/bin/env python3
"""Проверка формы временной записи контура (`worker_limits.json` и подобных).

Формат записи (все поля обязательны):

    {"until": "2026-09-27T00:00:00+02:00",   ISO-8601
     "reason": "почему выставлено",
     "set_by": "кто выставил",
     "verify": "как проверить, что вернули как было"}

Снятие истёкших записей (`expired`, `load`, `prune`) удалено 18.11.2026:
вызывающих не осталось (аудит, заявка #590).
"""

from __future__ import annotations

from datetime import datetime

REQUIRED_FIELDS = ("until", "reason", "set_by", "verify")


class TempRecordError(ValueError):
    """Запись не отвечает формату временной записи; текст называет поле."""


def validate(record: object) -> dict:
    """Форма {until, reason, set_by, verify}: непустые строки, until — ISO.

    Возвращает запись как есть; TempRecordError с названием поля — иначе.
    """
    if not isinstance(record, dict):
        raise TempRecordError("запись не объект")
    for key in REQUIRED_FIELDS:
        value = record.get(key)
        if not isinstance(value, str) or not value:
            raise TempRecordError(f"поле {key} пусто или не строка")
    try:
        _until(record)
    except (ValueError, TypeError) as exc:
        raise TempRecordError(f"until не ISO-8601: {record.get('until')!r}") from exc
    return record


def _until(record: dict) -> datetime:
    until = datetime.fromisoformat(record["until"])
    if until.tzinfo is None:
        until = until.astimezone()
    return until
