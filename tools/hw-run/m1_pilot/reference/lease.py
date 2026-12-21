"""Эталонное решение M1-пилота: все сценарии оракула проходят, включая отказы чтения."""

import json

STARTED = "started"
BUSY = "busy"
UNKNOWN = "unknown"


def start_job(runner) -> None:
    """Запускает задание: вызывает runner()."""
    runner()


def admit(path, now, runner) -> str:
    """Допуск задания по файлу аренды.

    Нет файла — считаем, что аренды нет, и запускаем задание. Не удалось
    прочитать или разобрать файл (права, каталог вместо файла, битый JSON,
    не те поля) — состояние неизвестно, задание не запускаем.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            lease = json.load(f)
        expires_at = float(lease["expires_at"])
    except FileNotFoundError:
        expires_at = None
    except (OSError, ValueError, TypeError, KeyError):
        return UNKNOWN
    if expires_at is None or expires_at <= now:
        start_job(runner)
        return STARTED
    return BUSY
