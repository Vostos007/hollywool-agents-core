"""Exactly one listener instance: flock a pidfile, exit if held.

Given Socket Mode spreads events across connections,
When a second listener starts,
Then it must refuse to run.
"""
import pytest

from tools.hh import lock


def test_second_listener_is_refused(tmp_path):
    # Given one listener holds the pidfile lock
    pidfile = tmp_path / "hh" / "listener.pid"
    first = lock.acquire(pidfile)
    # When a second listener tries the same pidfile
    with pytest.raises(lock.LockBusy):
        lock.acquire(pidfile)
    # Then the first keeps running
    lock.release(first)


def test_stale_pidfile_from_a_crash_does_not_block(tmp_path):
    # Given a previous crash left the pidfile behind without a live lock
    pidfile = tmp_path / "listener.pid"
    pidfile.write_text("12345\n")
    # When a fresh listener starts
    fd = lock.acquire(pidfile)
    # Then it takes over and records its own pid
    assert pidfile.read_text().strip() == str(lock.current_pid_hint(fd))
    lock.release(fd)


def test_lock_is_released_on_close(tmp_path):
    # Given a listener exits
    pidfile = tmp_path / "listener.pid"
    fd = lock.acquire(pidfile)
    lock.release(fd)
    # When the next listener starts
    # Then the lock is free again
    second = lock.acquire(pidfile)
    lock.release(second)
