"""Dated quota blocks. No provider output or environment values are persisted."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import stat
import sys
import uuid

import hw_scores

SAFE_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}\Z")
SAFE_JOB = re.compile(r"job-[A-Za-z0-9-]{1,80}\Z")
RESET_ZONE = dt.timezone(dt.timedelta(hours=-12))
REQUIRED_FIELDS = frozenset({"reset_date", "job_id", "noticed_at"})
OPTIONAL_FIELDS = frozenset({"reset_at"})
MAX_BYTES = 1024 * 1024


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def path() -> Path:
    return hw_scores.scores_path().with_name("limits.json")


def _warn() -> None:
    # Neither the exception nor the file content/path is safe to repeat.
    print("hw-run warning: limits.json не читается или не записан; блоки не применены", file=sys.stderr)


def _expires(reset: dt.date) -> dt.datetime:
    """Конец дня сброса по UTC−12 (Cursor monthly): 12:00Z следующих суток."""
    return dt.datetime.combine(reset + dt.timedelta(days=1), dt.time(), RESET_ZONE)


def _expires_of(record: dict) -> dt.datetime:
    """Точный момент из reset_at (z.ai 1308) или конец дня reset_date."""
    stamp = record.get("reset_at")
    if stamp is not None:
        when = dt.datetime.fromisoformat(stamp)
        if when.tzinfo is None:
            raise ValueError("reset_at needs a timezone")
        return when
    return _expires(dt.date.fromisoformat(record["reset_date"]))


def _record(value) -> dict:
    if not isinstance(value, dict) or not REQUIRED_FIELDS <= set(value) <= REQUIRED_FIELDS | OPTIONAL_FIELDS:
        raise ValueError("invalid limit record")
    reset = dt.date.fromisoformat(value["reset_date"])
    noticed = dt.datetime.fromisoformat(value["noticed_at"])
    if noticed.tzinfo is None or not SAFE_JOB.fullmatch(value["job_id"]):
        raise ValueError("invalid limit provenance")
    if "reset_at" in value:
        when = dt.datetime.fromisoformat(value["reset_at"])
        if when.tzinfo is None or when.date() != reset:
            raise ValueError("invalid reset_at")
    else:
        _expires(reset)  # reject unrepresentable end-of-day dates at the boundary
    return value


def active() -> dict:
    try:
        handle, _ = hw_scores._read_small(path(), MAX_BYTES)
        with handle:
            data = json.loads(handle.read(MAX_BYTES + 1))
        if not isinstance(data, dict):
            raise ValueError("invalid limits")
        result = {}
        for key, value in data.items():
            if not SAFE_KEY.fullmatch(key):
                raise ValueError("invalid quota key")
            record = _record(value)
            if now() < _expires_of(record):
                result[key] = record
        return result
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        _warn()
        return {}


def _update(key: str, record: dict | None) -> bool:
    """Stable lock inode, atomic replace in a pinned private directory, bounded lock wait."""
    if not isinstance(key, str) or not SAFE_KEY.fullmatch(key):
        _warn()
        return False
    target = path()
    try:
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        directory = hw_scores._open_private_directory(target.parent)
        try:
            lock = os.open("limits.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                           0o600, dir_fd=directory)
            try:
                st = os.fstat(lock)
                if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                        or stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1):
                    raise ValueError("unsafe lock")
                hw_scores._lock_exclusive(lock)
                data = active()
                if record is None:
                    data.pop(key, None)
                else:
                    data[key] = _record(record)
                temporary = f"limits.{uuid.uuid4().hex}.tmp"
                try:
                    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=directory)
                    with os.fdopen(fd, "w") as handle:
                        json.dump(data, handle, ensure_ascii=False)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temporary, target.name, src_dir_fd=directory, dst_dir_fd=directory)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=directory)
                    except FileNotFoundError:
                        pass
            finally:
                os.close(lock)
        finally:
            os.close(directory)
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        _warn()
        return False


def remember(key: str, reset: dt.date | dt.datetime, job_id: str) -> bool:
    """Блок до конца дня reset (date) или до точного момента reset (datetime с зоной)."""
    if isinstance(reset, dt.datetime):
        if reset.tzinfo is None:
            _warn()
            return False
        payload = {"reset_date": reset.date().isoformat(), "reset_at": reset.isoformat(),
                   "job_id": job_id, "noticed_at": now().isoformat()}
    else:
        payload = {"reset_date": reset.isoformat(), "job_id": job_id,
                   "noticed_at": now().isoformat()}
    return _update(key, payload)


def clear(key: str) -> bool:
    return _update(key, None)


def reason(key: str, blocks: dict) -> str | None:
    record = blocks.get(key)
    if record is None:
        return None
    if record.get("reset_at"):
        when = dt.datetime.fromisoformat(record["reset_at"])
        return f"лимит {key} до {when:%d.%m.%Y %H:%M %Z}".strip()
    reset = dt.date.fromisoformat(record["reset_date"])
    return f"лимит {key} до {reset:%d.%m.%Y}"
