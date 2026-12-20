"""Check listener progress from a separate systemd timer.

Heartbeat and restart decisions are independent. The beat is read from
the listener's state.db read-only; everything the watchdog remembers
between ticks lives in its own state file.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from math import isfinite
from pathlib import Path

from tools.hh import config, orchestrator
from tools.hh.failure_notify import SEND_ERROR, inbox_sender
from tools.hh.workrun import CommandRunner

STALE_AFTER_S = 300
# An unreadable beat keeps the previous health for at most this many
# consecutive ticks; the tick after that is an outage. One blip (a locked
# read, one skipped timer run) must not page (finding R2-3), but a
# permanently unreadable db must not hide a dead listener either (R2-2).
UNKNOWN_TICKS = 2
# The busy window one turn publishes is capped at the model timeout plus a
# delivery grace; the stored value is clamped to the same cap when the
# deadline is computed (R2-4: a garbage busy_until like 1e15 must not mute
# the watchdog forever).
TURN_BUSY_CAP_S = orchestrator.TURN_BUSY_WINDOW_S
STALE_NOTICE = "бот H_H не отвечает больше пяти минут."
UNKNOWN_NOTICE = "не удалось проверить, работает ли бот H_H."
RESTART_WINDOW_S = 3600
RESTART_THRESHOLD = 3
STATE_NAME = "watchdog-state.json"
# Round 4, review finding 5: one exclusive flock over the whole
# read-assess-notify-save cycle; a second tick that cannot take it exits
# without action (no second DM, no save race).
LOCK_NAME = STATE_NAME + ".lock"


class Health(StrEnum):
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Restarts:
    counter: int | None = None
    deltas: tuple[tuple[float, int], ...] = ()
    notified: bool = False


@dataclass(frozen=True)
class State:
    """Everything the watchdog remembers between ticks (its own file)."""

    health: Health = Health.HEALTHY
    unknown_streak: int = 0
    notified: bool = False
    restarts: Restarts = Restarts()


@dataclass(frozen=True)
class Beat:
    """A read heartbeat row: beat_at plus the in-flight turn windows, if any.

    PR-1b R2 fix 6: the dispatcher's work turn publishes its OWN window
    (work_busy_until), separate from a regular model turn's busy_until; the
    deadline extends over whichever ends later (both clamped).
    """

    beat_at: float
    busy_until: float | None = None
    work_busy_until: float | None = None


@dataclass(frozen=True)
class Unreadable:
    """The beat could not be read: missing file/table/row, corrupt, locked,
    any sqlite error — one bucket for the decision (finding R2-3)."""

    kind: str


Observation = Beat | Unreadable


def assess(now: float, observation: Observation, prev: State) -> tuple[Health, bool, State]:
    """The one decision: health now, whether this tick pages, the state to keep.

    ok: healthy while now <= effective_deadline (stale threshold, extended
    by the turn's busy window clamped to the turn cap), unhealthy past it.
    unreadable: unknown — it keeps the previous health for up to
    UNKNOWN_TICKS consecutive ticks; the next one is unhealthy. A page
    fires exactly once per outage: healthy resets the mark, unknown never
    touches it.
    """
    if isinstance(observation, Unreadable):
        streak = prev.unknown_streak + 1
        health = prev.health if streak <= UNKNOWN_TICKS else Health.UNHEALTHY
        page = health is Health.UNHEALTHY and not prev.notified
        return health, page, State(health, streak, prev.notified or page)
    if now <= effective_deadline(observation):
        return Health.HEALTHY, False, State()
    return Health.UNHEALTHY, not prev.notified, State(Health.UNHEALTHY, 0, True)


def assess_restarts(now: float, counter: int | None, prev: Restarts) -> tuple[int, Restarts]:
    """Return the count to notify (0 for silence) and the next restart state.

    Deltas are dated at the tick that observes them. At exactly one hour
    they drop out; an empty window before the new reading re-arms the alarm.
    """
    deltas = tuple((at, delta) for at, delta in prev.deltas if at > now - RESTART_WINDOW_S)
    notified = prev.notified and bool(deltas)
    if counter is None:
        return 0, Restarts(prev.counter, deltas, notified)
    if prev.counter is not None and counter > prev.counter:
        deltas += ((now, counter - prev.counter),)
    total = sum(delta for _, delta in deltas)
    alarm = total >= RESTART_THRESHOLD and not notified
    return total if alarm else 0, Restarts(counter, deltas, notified or alarm)


def effective_deadline(beat: Beat) -> float:
    """beat + STALE_AFTER_S, extended by each busy window clamped to the turn cap.

    PR-1b R2 fix 6: the max of BOTH windows (a regular turn's and a work
    turn's) — either one alone keeps the listener healthy while it runs.
    """
    base = beat.beat_at + STALE_AFTER_S
    for busy in (beat.busy_until, beat.work_busy_until):
        if busy is None or not isfinite(busy):
            continue
        base = max(base, min(busy, beat.beat_at + TURN_BUSY_CAP_S))
    return base


def read_beat(path: Path) -> Observation:
    """The single heartbeat row of the listener db, or why it cannot be read.

    Never raises for an expected failure and never writes: the listener db
    is read read-only and stays the listener's.
    """
    if not path.exists():
        return Unreadable("missing file")
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT beat_at, busy_until, work_busy_until FROM heartbeat WHERE singleton = 1"
            ).fetchone()
    except sqlite3.Error as exc:
        return Unreadable(_kind(exc))
    if row is None:
        return Unreadable("missing row")
    beat_at, busy_until, work_busy_until = row
    if not isinstance(beat_at, (int, float)) or not isfinite(beat_at):
        return Unreadable("corrupt beat")
    busy = busy_until if isinstance(busy_until, (int, float)) and isfinite(busy_until) else None
    work = (work_busy_until if isinstance(work_busy_until, (int, float))
            and isfinite(work_busy_until) else None)
    return Beat(float(beat_at), busy, work)


def _kind(exc: sqlite3.Error) -> str:
    """A plain word for the log-free observation; never the exception text."""
    text = str(exc).lower()
    if "no such table" in text:
        return "missing table"
    if "locked" in text or "busy" in text:
        return "locked"
    if "not a database" in text or "malformed" in text:
        return "corrupt"
    return "unreadable"


def read_restarts(runner: CommandRunner) -> int | None:
    # The user bus needs its address/runtime dir, not the watchdog's Slack token.
    env = {key: os.environ[key] for key in ("PATH", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
           if key in os.environ}
    result = runner.run(
        ["systemctl", "--user", "show", "hh-listener.service", "-p", "NRestarts", "--value"],
        timeout=5, env=env,
    )
    if result["exit"] == 0 and not result["timeout"]:
        raw = result["stdout"].strip()
        if raw.isdigit() and len(raw) <= 20:  # at most an unsigned 64-bit counter
            return int(raw)
    print("watchdog: NRestarts unreadable", file=sys.stderr)
    return None


def _load_restarts(data: object) -> Restarts:
    if not isinstance(data, dict):
        return Restarts()
    counter, deltas, notified = (data.get(key) for key in ("counter", "deltas", "notified"))
    if type(counter) is not int or counter < 0 or not isinstance(deltas, list) or type(notified) is not bool:
        return Restarts()
    decoded = []
    for sample in deltas:
        if not isinstance(sample, list) or len(sample) != 2:
            return Restarts()
        at, delta = sample
        if type(at) not in (int, float) or not float("-inf") < at < float("inf"):
            return Restarts()
        if type(delta) is not int or delta <= 0:
            return Restarts()
        decoded.append((at, delta))
    return Restarts(counter, tuple(decoded), notified)


def load_state(path: Path) -> State:
    """The remembered state; anything missing or malformed starts anew."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return State()
    if not isinstance(data, dict):
        return State()
    health = data.get("health")
    streak = data.get("unknown_streak")
    notified = data.get("notified")
    if health not in (Health.HEALTHY.value, Health.UNHEALTHY.value):
        return State()
    if not isinstance(streak, int) or isinstance(streak, bool) or streak < 0:
        return State()
    if not isinstance(notified, bool):
        return State()
    return State(Health(health), streak, notified, _load_restarts(data.get("restarts")))


def save_state(path: Path, state: State) -> None:
    """Atomic save, always 0600: mkstemp, fsync, replace (round 4, finding 4).

    A fixed .tmp inherited the mode of whatever was left there by a crashed
    run; mkstemp creates 0600 under any umask, the write is fsynced, and the
    chmod before replace makes the final file's mode never depend on
    leftovers. No temp file survives the save.
    """
    data = {
        "health": state.health.value,
        "unknown_streak": state.unknown_streak,
        "notified": state.notified,
    }
    if state.restarts.counter is not None:
        data["restarts"] = asdict(state.restarts)
    payload = json.dumps(data)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _save_best_effort(path: Path, state: State) -> None:
    try:
        save_state(path, state)
    except OSError as exc:
        print(f"watchdog: state save failed: {errno.errorcode.get(exc.errno or 0, exc.errno)}",
              file=sys.stderr)


def check(state_dir: Path, *, now: float, notify: Callable[[str], None],
          runner: CommandRunner | None = None) -> None:
    """One tick: read, decide, page, remember. Without a runner, read only the beat.

    The whole cycle runs under one exclusive flock on LOCK_NAME next to the
    state file (round 4, review finding 5): two ticks that start together
    cannot both read the same mark and both DM - the loser exits 0 without
    action, and the save never races.
    """
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_fd = os.open(state_dir / LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            # Round 5, review finding 1: only EWOULDBLOCK/EAGAIN means
            # "another tick owns this cycle". Any other lock error (ENOLCK,
            # ENOSYS, ...) must fail the run visibly - a timer that reports
            # success for a check that never ran would mute the watchdog.
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                return
            print(f"watchdog: flock failed: {errno.errorcode.get(exc.errno, exc.errno)}",
                  file=sys.stderr)
            raise
        try:
            state_path = state_dir / STATE_NAME
            prev = load_state(state_path)
            observation = read_beat(state_dir / "state.db")
            _health, page, state = assess(now, observation, prev)
            counter = read_restarts(runner) if runner is not None else None
            count, restarts = assess_restarts(now, counter, prev.restarts)
            # Send first, save once (as before PR-4a2): a full disk never mutes
            # the coordinator record and costs no extra write. Only when a send fails,
            # remember what did go out plus everything this tick observed
            # (heartbeat outcome, restart window, counter), then fail the run:
            # the rejected notice alone is retried next tick.
            sent = replace(state, notified=state.notified and not page,
                           restarts=replace(restarts, notified=restarts.notified and not count))
            try:
                if page:
                    notify(STALE_NOTICE if isinstance(observation, Beat) else UNKNOWN_NOTICE)
                    sent = replace(sent, notified=True)
                if count:
                    notify(f"бот H_H перезапускался {count} раз за последний час — похоже, он падает")
            except Exception:
                _save_best_effort(state_path, sent)
                raise
            save_state(state_path, replace(state, restarts=restarts))
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def main(*, clock: Callable[[], float] = time.time) -> int:
    try:
        config.protect_listener()
        # The coordinator inbox (owner decision 17.12.2026): a dead listener is
        # noticed by an issue when gh works, by the fallback file when not —
        # never a Slack DM. One Inbox instance per watchdog process.
        box = inbox_sender()()

        def notify(text: str) -> None:
            # The tick time separates episodes: an unconfirmed page repeats
            # next tick, like the old re-DM. Non-blocking and drain-free: a
            # foreign gh drain holding the fallback lock (or a slow gh) must
            # not stall the page or the health-check lock.
            # Non-blocking with short local retries: the append critical
            # section is tiny (no gh in it), so a foreign drain's brief hold
            # passes; a longer one (its gh backlog) must NOT stall the health
            # check — the submit then fails, the state save keeps
            # notified=false and the next tick re-pages (same as the old
            # failed-DM path: a page the incident outlives is lost honestly).
            for _ in range(6):
                if box.submit(f"watchdog:{time.time_ns()}:{text[:24]}", "H_H: watchdog", [text],
                              drain_now=False, blocking=False):
                    return
                time.sleep(0.1)
            raise OSError("sink lock busy")

        # A dead listener cannot drain the fallback file: the watchdog picks up
        # leftover records (its own and the OnFailure unit's) every tick —
        # AFTER the health check, non-blocking, and on every exit path of the
        # check, so a failed page does not skip the drain either.
        try:
            check(Path.home() / ".local" / "state" / "hh", now=clock(),
                  notify=notify, runner=CommandRunner())
        finally:
            try:
                box.drain(blocking=False)
            except Exception:  # noqa: BLE001 - the next tick retries the drain
                pass
    except (config.SecretError, OSError, ValueError, ImportError):
        print(SEND_ERROR, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
