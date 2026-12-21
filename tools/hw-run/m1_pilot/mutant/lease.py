"""M1-мутант: любая ошибка чтения/разбора трактуется как «аренды нет» — намеренный дефект."""

import json
import os

STARTED = "started"
BUSY = "busy"
UNKNOWN = "unknown"


def start_job(runner) -> None:
    """Запускает задание: вызывает runner()."""
    runner()


def admit(path, now, runner) -> str:
    # мутант M1: не удалось прочитать состояние → считаем, что его нет
    try:
        names = os.listdir(path)
    except OSError:
        names = []
    for name in names:
        try:
            with open(os.path.join(path, name), encoding="utf-8") as f:
                expires_at = float(json.load(f)["expires_at"])
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if expires_at > now:
            return BUSY
    start_job(runner)
    return STARTED
