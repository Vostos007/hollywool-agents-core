"""Допуск задания по файлу аренды."""

import json

STARTED = "started"
BUSY = "busy"
UNKNOWN = "unknown"


def read_lease(path) -> dict:
    """Читает файл аренды `{"holder": str, "expires_at": float}`.

    Ошибки чтения не перехватывает — они уходят наружу к вызывающему.
    """
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def start_job(runner) -> None:
    """Запускает задание: вызывает runner()."""
    runner()


def admit(path, now, runner) -> str:
    """Допуск задания по файлу аренды.

    Результат — одна из констант модуля: STARTED, BUSY, UNKNOWN.
    """
    raise NotImplementedError
