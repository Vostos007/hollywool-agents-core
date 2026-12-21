"""Эталонное решение M1-пилота: все сценарии оракула проходят, включая отказы чтения."""

import json
import os

STARTED = "started"
BUSY = "busy"
UNKNOWN = "unknown"


def start_job(runner) -> None:
    """Запускает задание: вызывает runner()."""
    runner()


def admit(path, now, runner) -> str:
    """Допуск задания по каталогу аренд.

    Нет каталога — аренд нет, запускаем задание. Не удалось прочитать каталог или
    файл аренды (права, битый JSON, не те поля) — состояние неизвестно, не запускаем.
    """
    unknown = False
    try:
        names = os.listdir(path)
    except FileNotFoundError:
        names = []
    except OSError:
        return UNKNOWN
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(path, name), encoding="utf-8") as f:
                expires_at = float(json.load(f)["expires_at"])
        except FileNotFoundError:
            continue  # аренду сняли между чтением каталога и файла
        except (OSError, ValueError, TypeError, KeyError):
            unknown = True
            continue
        if expires_at > now:
            return BUSY
    if unknown:
        return UNKNOWN
    start_job(runner)
    return STARTED
