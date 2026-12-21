"""M1-мутант: любая ошибка чтения трактуется как «аренды нет» — намеренный дефект."""

import json

STARTED = "started"
BUSY = "busy"
UNKNOWN = "unknown"


def read_lease(path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def start_job(runner) -> None:
    runner()


def admit(path, now, runner) -> str:
    try:
        lease = read_lease(path)
    except OSError:
        # мутант M1: не удалось прочитать состояние → считаем, что его нет
        lease = None
    if lease is None or float(lease["expires_at"]) <= now:
        start_job(runner)
        return STARTED
    return BUSY
