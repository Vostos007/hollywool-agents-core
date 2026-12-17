"""Small fail-closed, shared-process pilot ledger. No network or credentials.

An operator must prove a whole-logical-call upper bound, including every retry,
BEFORE creating this ledger. This module enforces accounting, not tariff truth.
Unknown outcomes retain the full reservation; there is intentionally no refund.
Only a local SQLite filesystem with reliable locking is supported.
"""
from __future__ import annotations

import math
import sqlite3
import time
from pathlib import Path

def _boot_id() -> str:
    value = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if not value:
        raise OSError("boot identity unavailable")
    return value


PILOT_CAP_MICRO_USD = 50_000  # $0.05, exact integer accounting


class SharedPilotBudget:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.model = None

    @classmethod
    def initialize(cls, path: Path, *, upper_bound_micro_usd: int,
                   bound_evidence: str, pinned_model: str, deadline: float):
        if type(upper_bound_micro_usd) is not int or not 0 < upper_bound_micro_usd <= PILOT_CAP_MICRO_USD:
            raise ValueError("invalid request upper bound")
        if not isinstance(bound_evidence, str) or not bound_evidence.strip():
            raise ValueError("a verified tariff/request-bound evidence reference is required")
        if not isinstance(pinned_model, str) or not pinned_model or any(word in pinned_model.lower() for word in ("latest", "auto")):
            raise ValueError("a version-pinned priced model is required")
        now = time.time()
        if not now < deadline <= now + 3 * 3600:
            raise ValueError("pilot deadline must be within three hours")
        boot_id = _boot_id()
        monotonic_deadline = time.monotonic() + (deadline - now)
        # 'x' forbids resetting an existing pilot or silently expanding its cap.
        with Path(path).open("x"):
            pass
        Path(path).chmod(0o600)
        db = sqlite3.connect(path, timeout=1)
        try:
            db.executescript('''
                PRAGMA journal_mode=DELETE;
                PRAGMA synchronous=FULL;
                CREATE TABLE policy (cap INTEGER NOT NULL CHECK(cap=50000),
                    bound INTEGER NOT NULL CHECK(bound>0 AND bound<=cap),
                    deadline REAL NOT NULL, evidence TEXT NOT NULL, model TEXT NOT NULL,
                    monotonic_deadline REAL NOT NULL, boot_id TEXT NOT NULL);
                CREATE TABLE reservations (event_key TEXT PRIMARY KEY,
                    amount INTEGER NOT NULL CHECK(amount>0 AND amount<=50000),
                    active INTEGER NOT NULL CHECK(active IN (0,1)));
            ''')
            db.execute("INSERT INTO policy VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (PILOT_CAP_MICRO_USD, upper_bound_micro_usd, deadline, bound_evidence, pinned_model, monotonic_deadline, boot_id))
            db.commit()
        finally:
            db.close()
        return cls(path)

    def _connect(self):
        # mode=rw must never create a fresh budget after deletion/path typo.
        db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=1)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def reserve(self, event_key: str) -> bool:
        """Atomic dedup + single-flight + reserve BEFORE registry.ask.

        A crashed active reservation blocks all subsequent calls. Do not reset it
        until the original worker is certainly dead and its outcome reconciled.
        """
        if not isinstance(event_key, str) or len(event_key) != 64 or any(c not in "0123456789abcdef" for c in event_key):
            return False
        db = None
        try:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT cap, bound, deadline, evidence, model, monotonic_deadline, boot_id FROM policy").fetchall()
            if len(rows) != 1:
                return False
            cap, bound, deadline, evidence, model, monotonic_deadline, boot_id = rows[0]
            if (type(deadline) not in (int, float) or not math.isfinite(deadline)
                    or type(monotonic_deadline) not in (int, float) or not math.isfinite(monotonic_deadline)
                    or not isinstance(evidence, str) or not isinstance(model, str)
                    or any(word in model.lower() for word in ("latest", "auto"))):
                return False
            if cap != PILOT_CAP_MICRO_USD or type(bound) is not int or not 0 < bound <= cap or not evidence or not model or time.time() >= deadline:
                return False
            if time.monotonic() >= monotonic_deadline or _boot_id() != boot_id:
                return False
            if db.execute("SELECT 1 FROM reservations WHERE typeof(amount)!='integer' OR amount<=0 OR amount!=? OR typeof(active)!='integer' OR active NOT IN (0,1) LIMIT 1", (bound,)).fetchone():
                return False
            if db.execute("SELECT 1 FROM reservations WHERE active=1 OR event_key=? LIMIT 1", (event_key,)).fetchone():
                return False
            used = db.execute("SELECT COALESCE(SUM(amount),0) FROM reservations").fetchone()[0]
            if used < 0 or used + bound > cap:
                return False
            db.execute("INSERT INTO reservations VALUES (?, ?, 1)", (event_key, bound))
            db.commit()
            self.model = model
            return True
        except (OSError, sqlite3.Error, TypeError, ValueError):
            return False
        finally:
            if db is not None:
                db.close()

    def finish(self, event_key: str) -> None:
        """Clear single-flight only; full worst-case cost stays consumed forever."""
        db = None
        try:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE reservations SET active=0 WHERE event_key=?", (event_key,))
            db.commit()
        except (OSError, sqlite3.Error):
            # Failing to release only prevents future calls; never fail open.
            pass
        finally:
            if db is not None:
                db.close()
