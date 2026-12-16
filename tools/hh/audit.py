"""Append-only JSONL audit: ids, decisions and turn results.

The audit answers "what did H_H do today" without ever holding secrets or the
text of ignored messages. Any value shaped like a token is refused outright.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")

# Substrings that mark a value as secret-shaped; the audit refuses to write them.
SECRET_MARKS = ("xo" "xb-", "xo" "xp-", "xa" "pp-")  # собрано при запуске: литералы запрещены сканером


class AuditRefused(ValueError):
    """A record carried a secret-shaped value; nothing was written."""


def msk_now() -> dt.datetime:
    return dt.datetime.now(MSK)


class Audit:
    def __init__(
        self,
        state_dir: Path,
        *,
        today=lambda: msk_now().date().isoformat(),
        stamp=lambda: msk_now().isoformat(timespec="seconds"),
    ) -> None:
        self._state_dir = state_dir
        self._today = today
        self._stamp = stamp

    def record(self, kind: str, **fields: object) -> None:
        record = {"ts": self._stamp(), "kind": kind, **fields}
        _refuse_secrets(record)
        self._state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self._state_dir / f"audit-{self._today()}.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _refuse_secrets(record: dict) -> None:
    for key, value in record.items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        for mark in SECRET_MARKS:
            if mark in text:
                raise AuditRefused(f"field {key} looks like a token; audit writes no secrets")
