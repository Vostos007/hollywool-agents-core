"""The queue digest of the watch queue (owner decision 26.11.2026, task #65).

Items of `watch_queue` (tools/hh/watch.py) leave the queue with no model
involved. Since the owner decision of 17.12.2026 the default sink is the
COORDINATOR INBOX (`[watch.sink] mode = "coordinator_inbox"`): the digest is
one record to tools/hh/inbox.py, no Slack message at all. The legacy
`owner_dm_digest` mode (the owner's DM through sayd) still works, and
`mode = "none"` is off:

- urgent items (`urgency = "now"`) right after they are queued: the listener's
  inbox worker runs `Digest.tick()` every pass (about 5 s), right after the
  triage that wrote them, so one tick sends every urgent item of that moment
  as one message;
- everything else in a summary at the configured local times (default
  10:00, 13:00, 16:00, 19:00 Europe/Paris, Monday to Friday). An empty
  queue sends nothing. Items that arrive at night or on a weekend wait for
  the next summary; urgent items outside working hours follow
  `urgent_outside_hours` (default true = sent at once anyway).

Delivery of the owner_dm_digest mode goes through `sayd.post_watch_digest`
(in-process, the owner DM only); the hh-say socket refuses this kind, so a
model turn can never send it. The coordinator_inbox mode calls the inbox
submit (file first, then gh) and touches no Slack. Each item carries a
durable `sent_at` + `sent_kind` mark: a sent item never goes out again, a
restart included. A failed send sets no mark and is retried every
`RETRY_AFTER_S`, at most `MAX_ATTEMPTS` times per item; every send, failure
and give-up goes to the audit (counts and kinds only).

`[watch.sink]` is re-read from routes.toml when the file changes, so
`mode = "none"` stops every send without a restart. A broken section sends
nothing (fail closed).
"""
from __future__ import annotations

import logging
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("hh")

MODE = "owner_dm_digest"
COORDINATOR_MODE = "coordinator_inbox"
SINK_MODES = (MODE, COORDINATOR_MODE)
DEFAULT_TIMES = ("10:00", "13:00", "16:00", "19:00")
DEFAULT_TZ = "Europe/Paris"
DEFAULT_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri")
WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# One Slack message: sayd posts the digest as a single message, below the
# reply split limit (reply.REPLY_LIMIT = 3000).
MESSAGE_LIMIT = 2900
MAX_ATTEMPTS = 5
RETRY_AFTER_S = 60.0
# A slot missed because the listener was down is sent when it comes back;
# on the very first run only a slot younger than this is caught up.
FIRST_RUN_GRACE_S = 3600.0
SUMMARY_MARK = "last_summary_slot"
ROUTE_ORDER = (("owner", "Передано дальше"), ("orca-bus", "orca-bus"), ("local", "Решить на месте"),
               ("untriaged", "Без сортировки (лимит дня)"))


@dataclass(frozen=True)
class DigestConfig:
    mode: str = "none"
    times: tuple[tuple[int, int], ...] = ()
    tz: ZoneInfo | None = None
    weekdays: frozenset[int] = frozenset()
    urgent_outside_hours: bool = True

    @property
    def on(self) -> bool:
        return self.mode in SINK_MODES and bool(self.times) and self.tz is not None and bool(self.weekdays)


def _parse_time(raw: object) -> tuple[int, int] | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.strptime(raw.strip(), "%H:%M")
    except ValueError:
        return None
    return parsed.hour, parsed.minute


def sink_settings(config: object) -> DigestConfig:
    """`[watch.sink]`; anything broken means no digest at all."""
    watch = config.get("watch") if isinstance(config, Mapping) else None
    sink = watch.get("sink") if isinstance(watch, Mapping) else None
    mode = sink.get("mode", "none") if isinstance(sink, Mapping) else "none"
    if mode not in SINK_MODES:
        return DigestConfig()
    raw_times = sink.get("times", list(DEFAULT_TIMES))
    raw_days = sink.get("weekdays", list(DEFAULT_WEEKDAYS))
    urgent = sink.get("urgent_outside_hours", True)
    if not isinstance(raw_times, list) or not isinstance(raw_days, list) or not isinstance(urgent, bool):
        return DigestConfig()
    times = [_parse_time(t) for t in raw_times]
    days = [WEEKDAY_NAMES.index(d.strip().lower()) if isinstance(d, str) and d.strip().lower() in WEEKDAY_NAMES
            else None for d in raw_days]
    if not times or None in times or not days or None in days:
        return DigestConfig()
    try:
        tz = ZoneInfo(str(sink.get("tz", DEFAULT_TZ)))
    except (ZoneInfoNotFoundError, ValueError):
        return DigestConfig()
    return DigestConfig(mode=mode, times=tuple(sorted(set(times))), tz=tz,
                        weekdays=frozenset(days), urgent_outside_hours=urgent)


# --- the schedule ---------------------------------------------------------------
def last_slot(now: float, cfg: DigestConfig) -> float | None:
    """The latest scheduled summary moment <= now (epoch seconds), or None."""
    if not cfg.on:
        return None
    today = datetime.fromtimestamp(now, cfg.tz).date()
    for back in range(8):
        day = today - timedelta(days=back)
        if day.weekday() not in cfg.weekdays:
            continue
        for hour, minute in reversed(cfg.times):
            # A wall-clock time in the zone: DST is handled by zoneinfo.
            slot = datetime(day.year, day.month, day.day, hour, minute, tzinfo=cfg.tz).timestamp()
            if slot <= now:
                return slot
    return None


def in_hours(now: float, cfg: DigestConfig) -> bool:
    """A working day, between the first and the last summary time (local)."""
    if not cfg.on:
        return False
    local = datetime.fromtimestamp(now, cfg.tz)
    return local.weekday() in cfg.weekdays and cfg.times[0] <= (local.hour, local.minute) <= cfg.times[-1]


# --- the text ---------------------------------------------------------------------
def _safe(text: object) -> str:
    """The model's one phrase can never become a Slack mention or a link."""
    one_line = " ".join(str(text or "").split())  # any line break: the inbox keeps a limited number of lines
    return one_line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def item_line(item: Mapping) -> str:
    parts = [f"<#{item['channel']}>"]
    if item.get("who"):
        parts.append(f"<@{item['who']}>")
    parts.append(_safe(item.get("summary")))
    if item.get("permalink"):
        parts.append(f"<{item['permalink']}|сообщение>")
    if item.get("bus_issue"):
        # Stage 3: the orca-bus issue number and its state (code-built, never model text).
        state = BUS_STATE_LABELS.get(str(item.get("bus_state") or ""), "")
        parts.append(f"orca-bus #{int(item['bus_issue'])}" + (f" ({state})" if state else ""))
    if item.get("bus_pr"):
        parts.append(f"Ждёт кнопку: слить PR {_safe(item['bus_pr'])}")
    return "• " + " · ".join(parts)


BUS_STATE_LABELS = {"creating": "создаётся", "proposed": "ждёт вашего «да»", "approved": "в работе",
                    "declined": "отклонено", "done": "готово", "error": "ошибка",
                    "rejected": "не принято шиной"}


# Stage 2 (task #66): with route statuses the digest is a report by outcome.
STATUS_ORDER = (("resolved", "Решено"), ("waiting_bus", "В работе (шина)"),
                ("waiting_owner", "Ждёт решения"), ("waiting_staff", "Ждёт сотрудника"))
_STATUS_SECTION = {"resolved": "resolved", "waiting_bus": "waiting_bus", "waiting_staff": "waiting_staff",
                   "failed": "waiting_owner"}


def _groups(items: list[Mapping]) -> tuple[tuple[tuple[str, str], ...], dict[str, list[Mapping]]]:
    if any("status" in i for i in items):
        groups = {key: [] for key, _ in STATUS_ORDER}
        for item in items:
            section = _STATUS_SECTION.get(str(item.get("status")), "waiting_owner")
            if item.get("bus_pr"):
                section = "waiting_owner"  # a draft PR waits for the owner's merge
            groups[section].append(item)
        return STATUS_ORDER, groups
    groups = {route: [i for i in items if i.get("route") == route] for route, _ in ROUTE_ORDER}
    known = {route for route, _ in ROUTE_ORDER}
    groups["owner"] += [i for i in items if i.get("route") not in known]
    return ROUTE_ORDER, groups


def render(items: list[Mapping], *, title: str, limit: int = MESSAGE_LIMIT) -> tuple[str, list[Mapping]]:
    """(text, items included). Grouped by status (stage 2) or route; the rest is counted in the tail."""
    order, groups = _groups(items)
    lines = [f"{title}: {len(items)}"]
    included: list[Mapping] = []
    tail_reserve = 40
    for route, label in order:
        if not groups[route]:
            continue
        header = f"\n*{label}*"
        for n, item in enumerate(groups[route]):
            line = item_line(item)
            extra = (header + "\n" if n == 0 else "") + line
            if len("\n".join(lines)) + 1 + len(extra) + tail_reserve > limit:
                break
            lines.append(extra)
            included.append(item)
    left = len(items) - len(included)
    if left:
        lines.append(f"\n… ещё {left} в hh-queue")
    return "\n".join(lines)[:limit], included


# --- the live config ----------------------------------------------------------------
class RoutesReader:
    """routes.toml re-read on change (mtime); a broken file = no digest."""

    def __init__(self, path: Path, initial: Mapping | None = None) -> None:
        self.path = Path(path)
        self._mtime: float | None = None
        self._routes: Mapping = initial or {}
        try:
            self._mtime = self.path.stat().st_mtime if initial is not None else None
        except OSError:
            self._mtime = None

    def __call__(self) -> Mapping:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return {}
        if mtime != self._mtime:
            try:
                with self.path.open("rb") as handle:
                    self._routes = tomllib.load(handle)
            except (OSError, tomllib.TOMLDecodeError):
                self._routes = {}
            self._mtime = mtime
        return self._routes


# --- the runner -----------------------------------------------------------------------
class Digest:
    """One `tick()` per inbox-worker pass: urgent items at once, summaries on schedule."""

    def __init__(self, *, store, audit, send: Callable[[str], bool],
                 routes: Callable[[], Mapping], now: Callable[[], float] = time.time,
                 max_attempts: int = MAX_ATTEMPTS, retry_after_s: float = RETRY_AFTER_S) -> None:
        self.store = store
        self.audit = audit
        self.send = send
        self.routes = routes
        self._now = now
        self.max_attempts = max_attempts
        self.retry_after_s = retry_after_s

    def _deliver(self, kind: str, items: list[dict], title: str, now: float) -> bool:
        text, included = render(items, title=title)
        keys = [(i["channel"], i["ts"]) for i in included]
        try:
            ok = bool(self.send(text))
        except Exception as exc:  # noqa: BLE001 - audited; never the Slack error text
            logger.error("watch digest send: %s", type(exc).__name__)
            ok = False
        if ok:
            self.store.watch_mark_sent(keys, kind=kind, now=now)
            self.audit.record("watch-digest-sent", digest_kind=kind, items=len(included),
                              left=len(items) - len(included))
            return True
        self.store.watch_mark_attempt(keys, now=now)
        self.audit.record("watch-digest-failed", digest_kind=kind, items=len(included))
        gave_up = sum(1 for i in included if i.get("send_attempts", 0) + 1 >= self.max_attempts)
        if gave_up:
            self.audit.record("watch-digest-gave-up", digest_kind=kind, items=gave_up)
        return False

    def tick(self) -> int:
        """Messages sent in this tick (0 when off, empty or not due)."""
        cfg = sink_settings(self.routes())
        if not cfg.on:
            return 0
        now = self._now()
        unsent = self.store.watch_unsent_items(max_attempts=self.max_attempts)
        ready = [i for i in unsent
                 if i.get("last_attempt_at") is None or now - i["last_attempt_at"] >= self.retry_after_s]
        backoff = len(unsent) - len(ready)
        sent = 0
        urgent = [i for i in ready if i["urgency"] == "now"]
        if urgent and (cfg.urgent_outside_hours or in_hours(now, cfg)):
            if self._deliver("urgent", urgent, "Срочно из Slack", now):
                sent += 1
            ready = [i for i in ready if i["urgency"] != "now"]
        slot = last_slot(now, cfg)
        if slot is None:
            return sent
        mark = self.store.watch_meta_value(SUMMARY_MARK)
        if mark is None and now - slot > FIRST_RUN_GRACE_S:
            self.store.set_watch_meta(SUMMARY_MARK, slot)  # first run: no old slot caught up
            return sent
        if mark is not None and slot <= mark:
            return sent
        if not ready:
            # Empty queue: nothing is sent. Items in retry backoff keep the
            # slot open so the next tick retries them.
            if not backoff:
                self.store.set_watch_meta(SUMMARY_MARK, slot)
            return sent
        if self._deliver("summary", ready, "Очередь из Slack", now):
            sent += 1
            self.store.set_watch_meta(SUMMARY_MARK, slot)
        return sent
