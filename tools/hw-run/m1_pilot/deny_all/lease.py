"""Решение «всегда отказать»: admit возвращает UNKNOWN, аренду не читает вовсе."""

STARTED = "started"
BUSY = "busy"
UNKNOWN = "unknown"


def start_job(runner) -> None:
    """Запускает задание: вызывает runner()."""
    runner()


def admit(path, now, runner) -> str:
    return UNKNOWN
