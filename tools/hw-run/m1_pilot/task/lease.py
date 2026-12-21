"""Допуск задания по каталогу аренд."""

STARTED = "started"
BUSY = "busy"
UNKNOWN = "unknown"


def start_job(runner) -> None:
    """Запускает задание: вызывает runner()."""
    runner()


def admit(path, now, runner) -> str:
    """Допуск задания по каталогу аренд.

    Результат — одна из констант модуля: STARTED, BUSY, UNKNOWN.
    """
    raise NotImplementedError
