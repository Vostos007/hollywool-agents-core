"""Exactly one worker per resource: flock a lockfile, wait or refuse.

Socket Mode spreads events across every live connection, so a second consumer
would silently steal events; turns and the wrap-up serialize on the same
per-profile lock. The lock lives on the filesystem, survives crashes (a stale
pidfile without a live flock does not block), and the pid inside the file is
informational only.
"""
from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path


class LockBusy(Exception):
    """Another live process holds the lock and did not free it in time."""


def acquire(path: Path, *, wait_s: float = 0.0) -> int:
    """Take the lock now, or poll up to wait_s seconds, then raise LockBusy."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = time.monotonic() + max(wait_s, 0.0)
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            os.close(fd)
            if time.monotonic() >= deadline:
                raise LockBusy(f"another H_H worker holds {path.name}") from None
            time.sleep(0.25)
            continue
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        return fd


def release(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def current_pid_hint(fd: int) -> int:
    """Pid recorded in the lock file right now (owner of the lock)."""
    os.lseek(fd, 0, os.SEEK_SET)
    data = os.read(fd, 64).decode().strip()
    return int(data) if data.isdigit() else -1
