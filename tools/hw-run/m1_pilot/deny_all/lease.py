"""Решение «всегда отказать»: admit возвращает UNKNOWN, аренду не читает вовсе."""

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
    return UNKNOWN
