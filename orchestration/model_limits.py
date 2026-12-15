"""Хранилище лимитов моделей (worker_limits.json) — без зависимости от Jev.

Наряд refactor/model-limits-store: чтение, атомарная запись и запись под
замком вынесены из диспетчера Jev, чтобы движок hw-run
импортировал mark/unmark напрямую, не поднимая Jev. Контракт прежний:
битая запись отказывает чтение (RuntimeError, не молчит), все писатели идут
через один замок, файл пишется атомарно.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

try:  # соседи по orchestration/ при прямом запуске
    import temp_records
except ImportError:  # импорт как orchestration.* из тестов
    from orchestration import temp_records

LIMITS_RELATIVE = Path("orchestration/state/worker_limits.json")


def limits_path(home) -> Path:
    return Path(home) / LIMITS_RELATIVE


def load_limits(home) -> dict:
    """Действующие лимиты воркеров; битая запись — RuntimeError с названием поля.

    Наряд lanes-B (B5, аудит §7): проверка формы съехала в
    orchestration/temp_records.py (один жизненный цикл временных записей);
    контракт прежний — битая запись отказывает чтение, не молчит.
    """
    try:
        data = json.loads(limits_path(home).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    limits: dict = {}
    for name, record in data.items():
        try:
            temp_records.validate(record)
        except temp_records.TempRecordError as exc:
            raise RuntimeError(
                "временная запись без until/reason/set_by — удалите или оформите: "
                f"{name}: {exc}"
            ) from exc
        limits[name] = record
    return limits


def write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Уникальный tmp в том же каталоге: параллельные писатели не портят чужой tmp.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def locked_limits_update(home, apply) -> bool:
    """Единый путь записи worker_limits.json: один замок, чтение, правка, атомарная
    запись. Через него идут ВСЕ писатели (CLI mark/unmark и автоотметка hw-run),
    поэтому параллельная запись не теряет отметки. Замок запуска ретированного
    Jev-сервиса не поднимает."""
    path = limits_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(path.parent / "worker_limits.lock",
                      os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        data = load_limits(home)
        changed = apply(data)
        if changed:
            write_atomic(path, data)
        return changed
    finally:
        os.close(lock_fd)


def mark(home, model_id: str, until_iso: str) -> None:
    """Поставить лимит модели до метки ISO; запись атомарная, битая метка — ValueError."""
    datetime.fromisoformat(until_iso)

    def _apply(data: dict) -> bool:
        data[model_id] = {
            "until": until_iso,
            "reason": "manual CLI limit",
            "set_by": "dispatch",
            "verify": "check worker availability",
        }
        return True

    locked_limits_update(home, _apply)


def unmark(home, model_id: str) -> bool:
    """Снять лимит модели; True — была и снята, False — её не было."""
    def _apply(data: dict) -> bool:
        if model_id not in data:
            return False
        del data[model_id]
        return True

    return locked_limits_update(home, _apply)
