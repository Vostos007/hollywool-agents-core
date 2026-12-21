"""M1-мутант: любая ошибка чтения/разбора трактуется как «аренды нет» — намеренный дефект."""

import json

STARTED = "started"
BUSY = "busy"
UNKNOWN = "unknown"


def start_job(runner) -> None:
    """Запускает задание: вызывает runner()."""
    runner()


def admit(path, now, runner) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            lease = json.load(f)
        expires_at = float(lease["expires_at"])
    except (OSError, ValueError, TypeError, KeyError):
        # мутант M1: не удалось прочитать состояние → считаем, что его нет
        expires_at = None
    if expires_at is None or expires_at <= now:
        start_job(runner)
        return STARTED
    return BUSY
