"""Эталонное решение M1-пилота: все 5 сценариев оракула проходят."""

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
    except FileNotFoundError:
        lease = None
    except OSError:  # PermissionError (EACCES), OSError (EIO) — состояние неизвестно
        return UNKNOWN
    if lease is None or float(lease["expires_at"]) <= now:
        start_job(runner)
        return STARTED
    return BUSY
