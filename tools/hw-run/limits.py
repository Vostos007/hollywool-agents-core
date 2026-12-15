"""Offline evaluation fixture. Account access is unavailable."""


def _read_orca():
    raise ValueError("Offline example")
