#!/usr/bin/env python3
"""Автономный user-level контроллер поэтапного разгона hw-run-jobs.slice (владелец 29.12.2026).

Делегированный единственный writer профилей S0–S2 (≤ 16 GiB MemoryHigh / 20 GiB MemoryMax)
для пользовательского среза hw-run-jobs.slice на HWwork. Работает поверх 5-минутного ряда
hw-capacity-sample (OnSuccess=/OnFailure=hw-capacity-ramp.service), без root/sudo, без
рестартов Orca и без изменения orca-worker.service, hw-permit, roster, CI-router и квот.

Инварианты (аудит Astra + ревью sol-pi 29.12.2026 + queue-capacity.md):
- Только три утверждённых профиля: S0 (10/12 GiB), S1 (14/18 GiB), S2 (16/20 GiB), CPUQuota=800%.
- Неизвестные метрики, устаревший снимок (>15 мин), разрыв ряда (>15 мин), смена boot_id или
  inode, активный HOLD, либо активный/draining/drift/stale/cooldown заём hw-memory-burst
  ЗАПРЕЩАЮТ повышение (fail-closed).
- Повышение S1→S2 требует ≥144 уникальных активных 5-мин интервалов (12 активных часов с
  живыми заданиями/scope или подтверждённо живыми ждущими), фиксация S2 → completed требует ≥288.
- Аварийный откат работает 24/7 (включая completed и заморозку) в две фазы: сначала снижается
  и подтверждается в ядре только MemoryHigh; MemoryMax снижается отдельным шагом только когда
  cgroup отсутствует либо memory.current + 1 GiB ≤ target_max (никогда при нечитаемом current).
- Состояние (state.json, events.jsonl) записывается атомарно ДО генерации morning_report.md.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

GIB = 1024**3
MIB = 1024**2
KIB = 1024
UTC = timezone.utc
PARIS = "Europe/Paris"

UNIT = "hw-run-jobs.slice"
WORKER_UNIT = "orca-worker.service"
PROFILES: dict[str, dict[str, int]] = {
    "S0": {"high": 10 * GIB, "max": 12 * GIB, "cpu_quota_pct": 800},
    "S1": {"high": 14 * GIB, "max": 18 * GIB, "cpu_quota_pct": 800},
    "S2": {"high": 16 * GIB, "max": 20 * GIB, "cpu_quota_pct": 800},
}
STAGE_ORDER = ("S0", "S1", "S2")

# Окна обкатки и пороги (утверждены владельцем в Раунде 2 lplan 29.12.2026)
SOAK_INTERVALS = {
    "S1": 144,  # 12 активных часов × 12 пятиминутных интервалов → переход S1→S2
    "S2": 288,  # 24 активных часа → переход в completed
}
BUCKET_S = 300
MAX_GAP_S = 15 * 60
MIN_ANCESTOR_HIGH_BYTES = 40 * GIB  # P0: user-997.slice обязан быть расширен ≥ 40 GiB до S1
PROMOTE_MEM_AVAIL_P10_MIB = 12 * 1024
PROMOTE_ANCESTOR_HEADROOM_P10_MIB = 4 * 1024
PROMOTE_ORCA_CPU_PSI_P90 = 15.0
PROMOTE_MEM_PSI_FULL_P90 = 1.0
SWAP_THRASH_CONSECUTIVE = 3
SWAP_THRASH_MEM_PSI = 0.5

EMERGENCY_MEM_AVAIL_MIB = 6 * 1024
EMERGENCY_MEM_PSI_FULL = 15.0
DRAIN_MARGIN_BYTES = 1 * GIB
FREEZE_AFTER_EMERGENCY_S = 48 * 3600
BURST_ACTIVE_PHASES = frozenset({"applying", "active", "draining", "drift", "stale"})
BURST_COOLDOWN_S = 15 * 60
QUIET_START_HOUR = 22
QUIET_END_HOUR = 7

CGROUP_ROOT = Path("/sys/fs/cgroup")
BURST_LEASE_PATH = Path("/run/hw-memory-burst/lease.json")
_BOOT_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EVENTS_ROTATE_BYTES = 16 * MIB


def _valid_boot_id(val: object) -> bool:
    return isinstance(val, str) and bool(_BOOT_ID_RE.fullmatch(val))


def _boot_seconds() -> int:
    return int(time.clock_gettime(time.CLOCK_BOOTTIME))


def _xdg_state() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")


def default_ramp_dir() -> Path:
    return _xdg_state() / "hw-capacity-ramp"


def default_sample_dir() -> Path:
    return _xdg_state() / "hw-capacity"


def default_permit_dir() -> Path:
    return Path(os.environ.get("HW_PERMIT_DIR") or _xdg_state() / "hw-permit")


def _jobs_cgroup_dir(cgroup_root: Path = CGROUP_ROOT, uid: int | None = None) -> Path:
    u = os.getuid() if uid is None else uid
    return (cgroup_root / "user.slice" / f"user-{u}.slice" / f"user@{u}.service"
            / "hw.slice" / "hw-run.slice" / UNIT)


def _ancestor_cgroup_dir(cgroup_root: Path = CGROUP_ROOT, uid: int | None = None) -> Path:
    u = os.getuid() if uid is None else uid
    return cgroup_root / "user.slice" / f"user-{u}.slice"


def _worker_cgroup_dir(cgroup_root: Path = CGROUP_ROOT) -> Path:
    return cgroup_root / "system.slice" / WORKER_UNIT


def _read_small(path: Path, limit: int = 1 << 20) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace", closefd=True) as fh:
            data = fh.read(limit + 1)
    except OSError:
        return None
    return data if len(data) <= limit else None


def _read_cgroup_limit(directory: Path, name: str) -> tuple[bool, int | None]:
    """Прочитать предел cgroup: (True, int) | (True, None для 'max') | (False, None при ошибке)."""
    raw = _read_small(directory / name, limit=64)
    if raw is None:
        return False, None
    s = raw.strip()
    if s == "max":
        return True, None
    if not s:
        return False, None
    try:
        return True, int(s)
    except ValueError:
        return False, None


def _read_cgroup_int(directory: Path, name: str) -> int | None:
    ok, val = _read_cgroup_limit(directory, name)
    return val if ok else None


def _dir_exists_strict(directory: Path) -> bool | None:
    """True если каталог существует, False при ENOENT/ENOTDIR, None при EACCES/иной ошибке."""
    try:
        info = os.lstat(directory)
        return stat.S_ISDIR(info.st_mode)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return False
        return None


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _append_event(ramp_dir: Path, event: dict[str, Any]) -> None:
    """Атомарно дописать строку в events.jsonl; сначала проверка читаемости по fd, затем ротация >= 16 МиБ."""
    path = ramp_dir / "events.jsonl"
    existing = ""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        fd = None
    if fd is not None:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"events.jsonl is not a regular file: {path}")
            if info.st_size >= EVENTS_ROTATE_BYTES:
                os.replace(path, ramp_dir / "events.jsonl.1")
            else:
                with os.fdopen(fd, "r", encoding="utf-8", errors="replace", closefd=False) as fh:
                    existing = fh.read(EVENTS_ROTATE_BYTES + 1)
                if len(existing) > EVENTS_ROTATE_BYTES:
                    os.replace(path, ramp_dir / "events.jsonl.1")
                    existing = ""
        finally:
            os.close(fd)
    if existing and not existing.endswith("\n"):
        existing += "\n"
    line = json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
    _atomic_write_text(path, existing + line, mode=0o600)


class RampLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def __enter__(self) -> bool:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            os.close(self._fd)
            self._fd = None
            return False

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def _parse_ts(ts: object) -> datetime | None:
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts).astimezone(UTC)
    except ValueError:
        return None


def _percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    idx = (len(ordered) - 1) * p
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)


def is_quiet_hours(now: datetime) -> bool:
    if ZoneInfo is None:
        return False
    paris = now.astimezone(ZoneInfo(PARIS))
    return paris.hour >= QUIET_START_HOUR or paris.hour < QUIET_END_HOUR


def _can_safely_lower_max(live: dict[str, Any], target_max: int) -> bool:
    """True ТОЛЬКО если cgroup достоверно отсутствует (exists is False) либо current + 1G <= target_max."""
    exists = live.get("exists")
    cur = live.get("current")
    if exists is False:
        return True
    if exists is True and isinstance(cur, int) and not isinstance(cur, bool):
        return cur + DRAIN_MARGIN_BYTES <= target_max
    return False  # нечитаемый каталог или нечитаемый memory.current -> fail-closed (только drain!)


def burst_blocker(
    lease_path: Path = BURST_LEASE_PATH,
    *,
    now_epoch: float | None = None,
    boot_clock: Callable[[], int] = _boot_seconds,
    host: Any | None = None,
) -> str | None:
    """Проверить /run/hw-memory-burst/lease.json (реальная схема hw_memory_burst.py) и live-сигналы при EACCES."""
    try:
        fd = os.open(lease_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            # Если самого каталога нет — займа с загрузки не было
            if _dir_exists_strict(lease_path.parent) is False:
                return None
            # Каталог есть, файла нет: проверяем таймер/лимиты если передан host
            if host is not None:
                if host.has_active_burst_timer():
                    return "burst_timer_active"
                if host.worker_limits_elevated():
                    return "burst_worker_elevated"
            return None
        if exc.errno in (errno.EACCES, errno.EPERM):
            # Корневой каталог 0700 root:root недоступен user-процессу — используем наблюдаемые сигналы fail-closed
            if host is None:
                return "burst_state_unreadable"
            if host.has_active_burst_timer():
                return "burst_timer_active"
            if host.worker_limits_elevated():
                return "burst_worker_elevated"
            try:
                dir_stat = os.stat(lease_path.parent)
            except OSError:
                return "burst_dir_unreadable"
            now_val = time.time() if now_epoch is None else now_epoch
            age = now_val - dir_stat.st_mtime
            if age < BURST_COOLDOWN_S:
                return "burst_recent_activity_cooldown"
            return None
        return "burst_state_unreadable"

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return "burst_state_not_regular"
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace", closefd=True) as fh:
            raw = fh.read(65537)
    except OSError:
        return "burst_state_unreadable"
    if len(raw) > 65536:
        return "burst_state_too_large"
    try:
        data = json.loads(raw)
    except ValueError:
        return "burst_state_corrupt"
    if not isinstance(data, dict):
        return "burst_state_invalid"
    phase = data.get("phase")
    if phase in BURST_ACTIVE_PHASES:
        return f"burst_phase_{phase}"
    if phase != "restored":
        return f"burst_phase_unknown:{phase}"
    # Реальный hw_memory_burst.py пишет поле `cooldown` в секундах CLOCK_BOOTTIME
    cooldown = data.get("cooldown")
    if not isinstance(cooldown, int) or isinstance(cooldown, bool):
        return "burst_cooldown_unknown"
    if boot_clock() < cooldown:
        return "burst_cooldown"
    return None


def load_samples(sample_dir: Path, since: datetime, now: datetime) -> list[dict[str, Any]]:
    """Прочитать валидные снимки hw-capacity-sample за период [since, now] (не глубже 7 дней)."""
    bounded_since = max(since, now - timedelta(days=7))
    start_day = bounded_since.astimezone(UTC).date()
    end_day = now.astimezone(UTC).date()
    rows: list[dict[str, Any]] = []
    cur = start_day
    while cur <= end_day:
        path = sample_dir / f"samples-{cur:%Y%m%d}.jsonl"
        text = _read_small(path, limit=64 * MIB)
        if text:
            for line in text.splitlines():
                if not line or "\ufffd" in line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(item, dict):
                    continue
                ts = _parse_ts(item.get("ts_utc"))
                if ts is not None and bounded_since <= ts <= now + timedelta(minutes=2):
                    item["_ts"] = ts
                    rows.append(item)
        cur += timedelta(days=1)
    rows.sort(key=lambda r: r["_ts"])
    return rows


def _is_active_sample(sample: dict[str, Any]) -> bool:
    """Интервал активен только при живых заданиях/scope или подтверждённо живых ждущих hw-permit."""
    detail = sample.get("jobs_detail")
    if isinstance(detail, dict) and isinstance(detail.get("running"), int) and not isinstance(detail.get("running"), bool) and detail["running"] >= 1:
        return True
    hw_run = sample.get("hw_run")
    if isinstance(hw_run, dict) and isinstance(hw_run.get("scopes"), int) and not isinstance(hw_run.get("scopes"), bool) and hw_run["scopes"] >= 1:
        return True
    waiting_alive = sample.get("permit_waiting_alive")
    if isinstance(waiting_alive, int) and not isinstance(waiting_alive, bool) and waiting_alive >= 1:
        return True
    return False


def _strict_oom_delta(sample: dict[str, Any]) -> int | None:
    """Fail-closed сумма d_memory_events_oom_kill: обязательны orca-worker, user_slice и ключ jobs."""
    groups = sample.get("groups")
    if not isinstance(groups, dict) or UNIT not in groups:
        return None
    worker = groups.get(WORKER_UNIT)
    anc = (sample.get("ancestors") or {}).get("user_slice") if isinstance(sample.get("ancestors"), dict) else None
    if not isinstance(worker, dict) or not isinstance(anc, dict):
        return None
    d_worker = worker.get("d_memory_events_oom_kill")
    d_anc = anc.get("d_memory_events_oom_kill")
    if type(d_worker) is not int or type(d_anc) is not int or d_worker < 0 or d_anc < 0:
        return None
    total = d_worker + d_anc
    jobs = groups[UNIT]
    if jobs is None:
        # Отсутствие cgroup допустимо только при простое (нет живых заданий и scopes)
        detail = sample.get("jobs_detail")
        hw_run = sample.get("hw_run")
        running = detail.get("running") if isinstance(detail, dict) else None
        scopes = hw_run.get("scopes") if isinstance(hw_run, dict) else None
        if (isinstance(running, int) and running >= 1) or (isinstance(scopes, int) and scopes >= 1):
            return None
        return total
    if not isinstance(jobs, dict) or type(jobs.get("d_memory_events_oom_kill")) is not int or jobs["d_memory_events_oom_kill"] < 0:
        return None
    return total + jobs["d_memory_events_oom_kill"]


def _any_positive_oom_delta(sample: dict[str, Any]) -> int:
    """Для 24/7 аварийного детектора: ловит любой положительный OOM, даже если соседний счётчик None."""
    total = 0
    groups = sample.get("groups") if isinstance(sample.get("groups"), dict) else {}
    for name in (WORKER_UNIT, UNIT):
        g = groups.get(name)
        if isinstance(g, dict) and type(g.get("d_memory_events_oom_kill")) is int and g["d_memory_events_oom_kill"] > 0:
            total += g["d_memory_events_oom_kill"]
    anc = (sample.get("ancestors") or {}).get("user_slice") if isinstance(sample.get("ancestors"), dict) else None
    if isinstance(anc, dict) and type(anc.get("d_memory_events_oom_kill")) is int and anc["d_memory_events_oom_kill"] > 0:
        total += anc["d_memory_events_oom_kill"]
    return total


def detect_emergency(sample: dict[str, Any]) -> list[str]:
    """Аварийные признаки на свежем снимке (проверяются каждые 5 мин 24/7)."""
    reasons: list[str] = []
    oom = _any_positive_oom_delta(sample)
    if oom > 0:
        reasons.append(f"oom_kill_delta={oom}")
    mem = sample.get("mem") if isinstance(sample.get("mem"), dict) else {}
    avail_kib = mem.get("available_kib")
    if isinstance(avail_kib, (int, float)) and not isinstance(avail_kib, bool) and (avail_kib / 1024.0) < EMERGENCY_MEM_AVAIL_MIB:
        reasons.append(f"mem_available_mib={avail_kib / 1024.0:.0f}<{EMERGENCY_MEM_AVAIL_MIB}")
    psi_mem = ((sample.get("psi") or {}).get("memory") or {}).get("full") or {}
    mem_full = psi_mem.get("avg60")
    if isinstance(mem_full, (int, float)) and not isinstance(mem_full, bool) and mem_full > EMERGENCY_MEM_PSI_FULL:
        reasons.append(f"mem_psi_full_avg60={mem_full:.2f}>{EMERGENCY_MEM_PSI_FULL}")
    return reasons


def evaluate_soak_window(samples: list[dict[str, Any]], required_active: int) -> dict[str, Any]:
    """Оценить непрерывный хвост снимков после последнего разрыва/смены boot_id/inode (fail-closed)."""
    if not samples:
        return {"ok": False, "reason": "no_samples", "active_intervals": 0}

    # Дедуплицируем по ts_utc (сохраняя последнюю запись)
    dedup_by_ts: dict[str, dict[str, Any]] = {}
    for s in samples:
        key = s.get("ts_utc")
        if isinstance(key, str):
            dedup_by_ts[key] = s
    ordered = sorted(dedup_by_ts.values(), key=lambda r: r["_ts"])
    if not ordered:
        return {"ok": False, "reason": "no_samples", "active_intervals": 0}

    # Берём непрерывный хвост без разрывов >15 мин и без смены boot_id / inode
    tail: list[dict[str, Any]] = [ordered[-1]]
    last_ts = ordered[-1]["_ts"]
    last_boot = ordered[-1].get("boot_id")
    if not _valid_boot_id(last_boot):
        return {"ok": False, "reason": "unknown_boot_id", "active_intervals": 0}
    seen_jobs_ino = ((ordered[-1].get("groups") or {}).get(UNIT) or {}).get("inode")
    seen_anc_ino = ((ordered[-1].get("ancestors") or {}).get("user_slice") or {}).get("inode")
    for s in reversed(ordered[:-1]):
        gap = (last_ts - s["_ts"]).total_seconds()
        if gap > MAX_GAP_S or gap < 0:
            break
        if s.get("boot_id") != last_boot:
            break
        jobs_ino = ((s.get("groups") or {}).get(UNIT) or {}).get("inode")
        if jobs_ino is not None:
            if seen_jobs_ino is not None and jobs_ino != seen_jobs_ino:
                break
            seen_jobs_ino = jobs_ino
        anc_ino = ((s.get("ancestors") or {}).get("user_slice") or {}).get("inode")
        if anc_ino is not None:
            if seen_anc_ino is not None and anc_ino != seen_anc_ino:
                break
            seen_anc_ino = anc_ino
        tail.append(s)
        last_ts = s["_ts"]
    tail.reverse()

    # Считаем уникальные 5-минутные активные интервалы (дубликаты строк в одном 5-мин ведре не считаются)
    active_buckets = {int(s["_ts"].timestamp() // BUCKET_S) for s in tail if _is_active_sample(s)}
    active_count = len(active_buckets)
    if active_count < required_active:
        return {"ok": False, "reason": f"need_active_intervals:{active_count}/{required_active}",
                "active_intervals": active_count, "total_tail": len(tail)}

    # Измеряем по всем снимкам непрерывного хвоста (строгий fail-closed при любых неизвестных метриках)
    avail_mibs: list[float] = []
    anc_headroom_mibs: list[float] = []
    orca_cpu_psis: list[float] = []
    mem_full_psis: list[float] = []
    swap_thrash_streak = 0
    max_swap_streak = 0

    for s in tail:
        oom = _strict_oom_delta(s)
        if oom is None:
            return {"ok": False, "reason": "unknown_oom_metric", "active_intervals": active_count}
        if oom > 0:
            return {"ok": False, "reason": f"oom_in_window:{oom}", "active_intervals": active_count}

        avail_kib = (s.get("mem") or {}).get("available_kib")
        if not isinstance(avail_kib, (int, float)) or isinstance(avail_kib, bool):
            return {"ok": False, "reason": "unknown_mem_available", "active_intervals": active_count}
        avail_mibs.append(avail_kib / 1024.0)

        anc = (s.get("ancestors") or {}).get("user_slice")
        if (not isinstance(anc, dict)
                or type(anc.get("memory_current")) is not int
                or type(anc.get("memory_high")) is not int):
            return {"ok": False, "reason": "unknown_ancestor_user_slice", "active_intervals": active_count}
        anc_headroom_mibs.append((anc["memory_high"] - anc["memory_current"]) / MIB)

        orca_g = (s.get("groups") or {}).get(WORKER_UNIT)
        orca_psi = (((orca_g or {}).get("psi") or {}).get("cpu") or {}).get("some") or {}
        if not isinstance(orca_psi.get("avg60"), (int, float)) or isinstance(orca_psi.get("avg60"), bool):
            return {"ok": False, "reason": "unknown_orca_cpu_psi", "active_intervals": active_count}
        orca_cpu_psis.append(float(orca_psi["avg60"]))

        mem_full = (((s.get("psi") or {}).get("memory") or {}).get("full") or {}).get("avg60")
        if not isinstance(mem_full, (int, float)) or isinstance(mem_full, bool):
            return {"ok": False, "reason": "unknown_mem_psi_full", "active_intervals": active_count}
        mem_full_psis.append(float(mem_full))

        vm = s.get("vmstat")
        if (not isinstance(vm, dict)
                or type(vm.get("d_pswpin")) is not int or type(vm.get("d_pswpout")) is not int
                or vm["d_pswpin"] < 0 or vm["d_pswpout"] < 0):
            return {"ok": False, "reason": "unknown_vmstat_delta", "active_intervals": active_count}
        if (vm["d_pswpin"] + vm["d_pswpout"]) > 0 and mem_full >= SWAP_THRASH_MEM_PSI:
            swap_thrash_streak += 1
            max_swap_streak = max(max_swap_streak, swap_thrash_streak)
        else:
            swap_thrash_streak = 0

    stats = {
        "active_intervals": active_count,
        "total_tail": len(tail),
        "mem_avail_p10_mib": round(_percentile(avail_mibs, 0.10), 1),
        "ancestor_headroom_p10_mib": round(_percentile(anc_headroom_mibs, 0.10), 1),
        "orca_cpu_psi_p90": round(_percentile(orca_cpu_psis, 0.90), 2),
        "mem_psi_full_p90": round(_percentile(mem_full_psis, 0.90), 2),
        "max_swap_thrash_streak": max_swap_streak,
    }
    if stats["mem_avail_p10_mib"] < PROMOTE_MEM_AVAIL_P10_MIB:
        return {"ok": False, "reason": f"mem_avail_p10_low:{stats['mem_avail_p10_mib']}", **stats}
    if stats["ancestor_headroom_p10_mib"] < PROMOTE_ANCESTOR_HEADROOM_P10_MIB:
        return {"ok": False, "reason": f"ancestor_headroom_p10_low:{stats['ancestor_headroom_p10_mib']}", **stats}
    if stats["orca_cpu_psi_p90"] >= PROMOTE_ORCA_CPU_PSI_P90:
        return {"ok": False, "reason": f"orca_cpu_psi_p90_high:{stats['orca_cpu_psi_p90']}", **stats}
    if stats["mem_psi_full_p90"] >= PROMOTE_MEM_PSI_FULL_P90:
        return {"ok": False, "reason": f"mem_psi_full_p90_high:{stats['mem_psi_full_p90']}", **stats}
    if max_swap_streak >= SWAP_THRASH_CONSECUTIVE:
        return {"ok": False, "reason": f"swap_thrash_streak:{max_swap_streak}", **stats}
    return {"ok": True, "reason": "gates_passed", **stats}


class SystemdUserHost:
    """User-level адаптер для hw-run-jobs.slice (без sudo) + прямое чтение cgroup ядра."""

    def __init__(self, cgroup_root: Path = CGROUP_ROOT, uid: int | None = None) -> None:
        self.cgroup_root = cgroup_root
        self.uid = os.getuid() if uid is None else uid

    def read_jobs_limits(self) -> dict[str, Any]:
        d = _jobs_cgroup_dir(self.cgroup_root, self.uid)
        exists = _dir_exists_strict(d)
        if exists is not True:
            return {"exists": exists, "current": None, "high": None, "max": None,
                    "high_ok": exists is False, "max_ok": exists is False}
        high_ok, high_val = _read_cgroup_limit(d, "memory.high")
        max_ok, max_val = _read_cgroup_limit(d, "memory.max")
        return {
            "exists": True,
            "current": _read_cgroup_int(d, "memory.current"),
            "high": high_val,
            "max": max_val,
            "high_ok": high_ok,
            "max_ok": max_ok,
        }

    def read_ancestor_limits(self) -> dict[str, Any]:
        d = _ancestor_cgroup_dir(self.cgroup_root, self.uid)
        exists = _dir_exists_strict(d)
        if exists is not True:
            return {"exists": exists, "current": None, "high": None, "max": None,
                    "high_ok": False, "max_ok": False}
        high_ok, high_val = _read_cgroup_limit(d, "memory.high")
        max_ok, max_val = _read_cgroup_limit(d, "memory.max")
        return {
            "exists": True,
            "current": _read_cgroup_int(d, "memory.current"),
            "high": high_val,
            "max": max_val,
            "high_ok": high_ok,
            "max_ok": max_ok,
        }

    def has_active_burst_timer(self) -> bool:
        try:
            done = subprocess.run(
                ["systemctl", "list-units", "--type=timer", "--state=active,activating",
                 "--no-legend", "--plain", "hw-memory-burst-*.timer"],
                capture_output=True, text=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return True  # fail-closed
        if done.returncode != 0:
            return True
        return bool(done.stdout.strip())

    def worker_limits_elevated(self) -> bool:
        """True (или fail-closed при ошибке чтения), если live-лимиты orca-worker выше настроенных."""
        try:
            done = subprocess.run(
                ["systemctl", "show", "--property=MemoryHigh", "--property=MemoryMax", WORKER_UNIT],
                capture_output=True, text=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return True
        if done.returncode != 0:
            return True
        cfg: dict[str, int | None] = {}
        for line in done.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                raw = v.strip()
                if raw in ("infinity", "max"):
                    cfg[k] = None
                elif raw.isdigit():
                    cfg[k] = int(raw)
                else:
                    return True  # fail-closed на неизвестном формате
        if "MemoryHigh" not in cfg or "MemoryMax" not in cfg:
            return True  # fail-closed: пустой/неполный ответ systemctl show
        d = _worker_cgroup_dir(self.cgroup_root)
        high_ok, live_high = _read_cgroup_limit(d, "memory.high")
        max_ok, live_max = _read_cgroup_limit(d, "memory.max")
        if not high_ok or not max_ok:
            return True  # fail-closed: нечитаемые live-лимиты orca-worker
        cfg_high = cfg["MemoryHigh"]
        cfg_max = cfg["MemoryMax"]
        if cfg_high is not None and (live_high is None or live_high > cfg_high):
            return True
        if cfg_max is not None and (live_max is None or live_max > cfg_max):
            return True
        return False

    def _apply_one(self, prop: str, expected_key: str, expected_val: int) -> dict[str, Any]:
        subprocess.run(
            ["systemctl", "--user", "set-property", UNIT, prop],
            check=True, capture_output=True, text=True, timeout=15,
        )
        actual = self.read_jobs_limits()
        if actual["exists"] is None:
            raise RuntimeError(f"cannot verify cgroup readback for {prop}: cgroup state unreadable")
        if actual["exists"] is True and actual[expected_key] != expected_val:
            raise RuntimeError(
                f"readback mismatch memory.{expected_key}: expected {expected_val}, got {actual[expected_key]}"
            )
        return actual

    def set_properties(
        self,
        *,
        high: int | None = None,
        max_bytes: int | None = None,
        order: str = "promote",
    ) -> dict[str, Any]:
        """Применить свойства пошагово с подтверждением ядра: promote = Max→High, rollback = High→recheck→Max."""
        actual = self.read_jobs_limits()
        if order == "rollback":
            if high is not None:
                actual = self._apply_one(f"MemoryHigh={high}", "high", high)
            if max_bytes is not None:
                # Повторная проверка memory.current ПОСЛЕ применения MemoryHigh перед снижением MemoryMax
                if not _can_safely_lower_max(actual, max_bytes):
                    return {**actual, "max_deferred": True}
                actual = self._apply_one(f"MemoryMax={max_bytes}", "max", max_bytes)
            return {**actual, "max_deferred": False}
        if max_bytes is not None:
            actual = self._apply_one(f"MemoryMax={max_bytes}", "max", max_bytes)
        if high is not None:
            actual = self._apply_one(f"MemoryHigh={high}", "high", high)
        return {**actual, "max_deferred": False}


def _summarize_waits(permit_dir: Path, since: datetime) -> dict[str, int]:
    totals: dict[str, int] = {}
    text = _read_small(permit_dir / "waits.jsonl", limit=32 * MIB)
    if not text:
        return totals
    for line in text.splitlines():
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ts = _parse_ts(row.get("ts"))
        if ts is None or ts < since:
            continue
        reasons = row.get("reasons")
        if isinstance(reasons, dict):
            for k, v in reasons.items():
                if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                    totals[k] = totals.get(k, 0) + int(v)
    return dict(sorted(totals.items(), key=lambda kv: -kv[1]))


def _write_report_best_effort(ramp_dir: Path, state: dict[str, Any], metrics: dict[str, Any],
                              permit_dir: Path, now: datetime) -> Path | None:
    try:
        since = _parse_ts(state.get("started_at")) or (now - timedelta(hours=36))
        waits = _summarize_waits(permit_dir, since)
        top_wait = next(iter(waits.items()), None)
        lines = [
            f"# Итог автономного разгона hw-run-jobs.slice ({now.strftime('%Y-%m-%d %H:%M UTC')})",
            "",
            f"- Фаза: `{state['phase']}` | Текущая ступень: `{state['stage']}` "
            f"({PROFILES[state['stage']]['high'] // GIB}G / {PROFILES[state['stage']]['max'] // GIB}G)",
            f"- Активных интервалов на ступени: {metrics.get('active_intervals', '—')}",
            f"- MemAvailable P10: {metrics.get('mem_avail_p10_mib', '—')} MiB",
            f"- Запас предка user-997.slice P10: {metrics.get('ancestor_headroom_p10_mib', '—')} MiB",
            f"- Orca CPU PSI P90: {metrics.get('orca_cpu_psi_p90', '—')}% | Mem PSI full P90: {metrics.get('mem_psi_full_p90', '—')}%",
            f"- Разбивка ожиданий hw-permit (сек): {json.dumps(waits, ensure_ascii=False) if waits else 'нет записей с причинами'}",
            f"- Следующее узкое место по waits.jsonl: {f'{top_wait[0]} ({top_wait[1]} с)' if top_wait else 'не выявлено'}",
        ]
        out = ramp_dir / "morning_report.md"
        _atomic_write_text(out, "\n".join(lines) + "\n")
        return out
    except Exception as exc:  # noqa: BLE001 — отчёт не должен ронять/терять уже записанное состояние
        print(f"hw-capacity-ramp: report warning: {exc}", file=sys.stderr)
        return None


def load_state(ramp_dir: Path, now: datetime) -> dict[str, Any]:
    path = ramp_dir / "state.json"
    raw = _read_small(path, limit=65536)
    if raw:
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("stage") in PROFILES:
            return data
    return {
        "schema": 1,
        "phase": "active",
        "stage": "S0",
        "stage_entered_at": now.isoformat(),
        "started_at": now.isoformat(),
        "freeze_until": None,
        "drain_target_stage": None,
        "last_emergency_sample_ts": None,
        "last_decision": "init",
        "last_checked_at": None,
        "pending_morning_report": False,
    }


def step(
    *,
    ramp_dir: Path,
    sample_dir: Path,
    permit_dir: Path,
    host: Any,
    burst_path: Path = BURST_LEASE_PATH,
    now: datetime | None = None,
    boot_clock: Callable[[], int] = _boot_seconds,
    dry_run: bool = False,
) -> dict[str, Any]:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    state = load_state(ramp_dir, now)
    state["last_checked_at"] = now.isoformat()

    def _finish(action: str, detail: dict[str, Any], *, write_report_metrics: dict[str, Any] | None = None) -> dict[str, Any]:
        state["last_decision"] = action
        if not dry_run:
            # Сначала атомарно фиксируем состояние и событие — только потом строим отчёт!
            _atomic_write_text(ramp_dir / "state.json", json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            if action not in ("hold_soak", "noop_completed", "blocked_freeze", "blocked_hold", "blocked_burst"):
                _append_event(ramp_dir, {"ts": now.isoformat(), "action": action, "stage": state["stage"],
                                         "phase": state["phase"], **detail})
            if write_report_metrics is not None:
                _write_report_best_effort(ramp_dir, state, write_report_metrics, permit_dir, now)
        return {"action": action, "state": state, "detail": detail}

    # 1. Загружаем снимки за окно ступени и свежайший снимок (для 24/7 аварийной проверки)
    entered = _parse_ts(state.get("stage_entered_at")) or (now - timedelta(hours=1))
    samples = load_samples(sample_dir, min(entered, now - timedelta(hours=1)), now)
    latest = samples[-1] if samples else None
    latest_fresh = latest is not None and (now - latest["_ts"]).total_seconds() <= MAX_GAP_S

    # 2. Если находимся в фазе drain после аварийного отката — пробуем завершить снижение MemoryMax,
    #    а при новом свежем аварийном снимке снижаем цель ещё на ступень (до S0)
    if state["phase"] == "draining":
        target = state.get("drain_target_stage") or "S0"
        if latest_fresh and latest.get("ts_utc") != state.get("last_emergency_sample_ts"):
            emerg = detect_emergency(latest)
            if emerg:
                state["last_emergency_sample_ts"] = latest.get("ts_utc")
                state["freeze_until"] = (now + timedelta(seconds=FREEZE_AFTER_EMERGENCY_S)).isoformat()
                t_idx = STAGE_ORDER.index(target)
                if t_idx > 0:
                    target = STAGE_ORDER[t_idx - 1]
                    state["drain_target_stage"] = target
                    if not dry_run:
                        host.set_properties(high=PROFILES[target]["high"], order="rollback")
        prof = PROFILES[target]
        live = host.read_jobs_limits()
        cur = live.get("current")
        if _can_safely_lower_max(live, prof["max"]):
            deferred = False
            if not dry_run:
                after = host.set_properties(high=prof["high"], max_bytes=prof["max"], order="rollback")
                deferred = bool(after.get("max_deferred"))
            if not deferred:
                state["stage"] = target
                state["phase"] = "active"
                state["drain_target_stage"] = None
                state["stage_entered_at"] = now.isoformat()
                return _finish("drain_completed", {"target": target, "memory_current": cur})
            return _finish("draining_wait", {"target": target, "memory_current": after.get("current"),
                                             "max_deferred": True, "need_le": prof["max"] - DRAIN_MARGIN_BYTES})
        return _finish("draining_wait", {"target": target, "memory_current": cur, "exists": live.get("exists"),
                                         "need_le": prof["max"] - DRAIN_MARGIN_BYTES})

    # 3. Аварийный откат (работает 24/7 даже при completed / freeze / quiet hours; дедуплицирован по ts_utc)
    if latest_fresh and latest.get("ts_utc") != state.get("last_emergency_sample_ts"):
        emerg = detect_emergency(latest)
        if emerg:
            state["last_emergency_sample_ts"] = latest.get("ts_utc")
            state["freeze_until"] = (now + timedelta(seconds=FREEZE_AFTER_EMERGENCY_S)).isoformat()
            idx = STAGE_ORDER.index(state["stage"])
            if idx > 0:
                target = STAGE_ORDER[idx - 1]
                prof = PROFILES[target]
                live = host.read_jobs_limits()
                cur = live.get("current")
                can_lower_max = _can_safely_lower_max(live, prof["max"])
                if not dry_run:
                    if can_lower_max:
                        after = host.set_properties(high=prof["high"], max_bytes=prof["max"], order="rollback")
                        if after.get("max_deferred"):
                            can_lower_max = False
                    else:
                        # Двухфазный безопасный откат: сначала только мягкий MemoryHigh
                        host.set_properties(high=prof["high"], order="rollback")
                if can_lower_max:
                    state["stage"] = target
                    state["phase"] = "active"
                    state["drain_target_stage"] = None
                    state["stage_entered_at"] = now.isoformat()
                else:
                    state["phase"] = "draining"
                    state["drain_target_stage"] = target
                state["pending_morning_report"] = True
                return _finish(
                    "emergency_rollback" if can_lower_max else "emergency_drain_started",
                    {"reasons": emerg, "target": target, "memory_current": cur, "exists": live.get("exists")},
                    write_report_metrics={"active_intervals": 0},
                )
            return _finish("emergency_frozen_at_s0", {"reasons": emerg})

    # 4. Если уже завершили разгон — остаёмся в пассивном мониторинге
    if state["phase"] == "completed":
        return _finish("noop_completed", {})

    # 5. Блокеры повышения (fail-closed)
    if (ramp_dir / "HOLD").exists():
        return _finish("blocked_hold", {"reason": "HOLD_file_present"})
    freeze_ts = _parse_ts(state.get("freeze_until"))
    if freeze_ts is not None and now < freeze_ts:
        return _finish("blocked_freeze", {"freeze_until": state["freeze_until"]})
    burst_reason = burst_blocker(burst_path, now_epoch=now.timestamp(), boot_clock=boot_clock, host=host)
    if burst_reason is not None:
        return _finish("blocked_burst", {"reason": burst_reason})
    if not latest_fresh:
        return _finish("blocked_no_fresh_sample", {})

    # 6. Первичный старт S0 -> S1 (сразу после подтверждения расширенного предка user-997.slice >= 40G)
    if state["stage"] == "S0":
        anc = host.read_ancestor_limits()
        if anc.get("exists") is not True or anc.get("current") is None:
            return _finish("blocked_ancestor_unreadable", {})
        anc_high = anc.get("high")
        if anc_high is None or anc_high < MIN_ANCESTOR_HIGH_BYTES:
            return _finish("blocked_ancestor_too_low", {"ancestor_high": anc_high, "need": MIN_ANCESTOR_HIGH_BYTES})
        if not _valid_boot_id(latest.get("boot_id")):
            return _finish("blocked_bootstrap_unknown_boot_id", {})
        boot_oom = _strict_oom_delta(latest)
        if boot_oom != 0:
            return _finish("blocked_bootstrap_oom_metric", {"oom_delta": boot_oom})
        vm = latest.get("vmstat")
        if (not isinstance(vm, dict)
                or type(vm.get("d_pswpin")) is not int or type(vm.get("d_pswpout")) is not int
                or vm["d_pswpin"] < 0 or vm["d_pswpout"] < 0):
            return _finish("blocked_bootstrap_vmstat_delta", {})
        avail_kib = (latest.get("mem") or {}).get("available_kib")
        if not isinstance(avail_kib, (int, float)) or isinstance(avail_kib, bool) or (avail_kib / 1024.0) < PROMOTE_MEM_AVAIL_P10_MIB:
            return _finish("blocked_mem_avail_bootstrap", {"available_kib": avail_kib})
        prof = PROFILES["S1"]
        if not dry_run:
            host.set_properties(max_bytes=prof["max"], high=prof["high"], order="promote")
        state["stage"] = "S1"
        state["stage_entered_at"] = now.isoformat()
        return _finish("promoted_S0_to_S1", {"high": prof["high"], "max": prof["max"], "ancestor_high": anc_high})

    # 7. Проверка окна обкатки для S1 -> S2 и S2 -> completed
    since_stage = [s for s in samples if s["_ts"] >= entered]
    req = SOAK_INTERVALS[state["stage"]]
    verdict = evaluate_soak_window(since_stage, required_active=req)
    if not verdict["ok"]:
        return _finish("hold_soak", verdict)

    if state["stage"] == "S1":
        prof = PROFILES["S2"]
        if not dry_run:
            host.set_properties(max_bytes=prof["max"], high=prof["high"], order="promote")
        state["stage"] = "S2"
        state["stage_entered_at"] = now.isoformat()
        return _finish("promoted_S1_to_S2", {"high": prof["high"], "max": prof["max"], **verdict})

    # state["stage"] == "S2" и 24 активных часа чисто пройдены -> completed
    state["phase"] = "completed"
    state["pending_morning_report"] = True
    return _finish("completed_S2", {**verdict, "quiet_hours": is_quiet_hours(now)}, write_report_metrics=verdict)


def manual_rollback(
    *,
    target: str,
    ramp_dir: Path,
    host: Any,
    now: datetime | None = None,
    dry_run: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Ручной откат: строго вниз (никогда не повышает ступень и не поднимает живые лимиты)."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    state = load_state(ramp_dir, now)
    cur_idx = STAGE_ORDER.index(state["stage"])
    tgt_idx = STAGE_ORDER.index(target)
    if tgt_idx > cur_idx:
        return 2, {"error": "rollback_cannot_promote", "current_stage": state["stage"], "target": target}
    prof = PROFILES[target]
    live = host.read_jobs_limits()
    if live.get("exists") is None:
        return 2, {"error": "rollback_live_limits_unreadable", "target": target, "live": live}
    if live.get("exists") is True and (not live.get("high_ok", True) or not live.get("max_ok", True)):
        return 2, {"error": "rollback_live_limits_unreadable", "target": target, "live": live}
    live_high, live_max = live.get("high"), live.get("max")
    if (isinstance(live_high, int) and prof["high"] > live_high) or (isinstance(live_max, int) and prof["max"] > live_max):
        return 2, {"error": "rollback_cannot_raise_live_limits", "target": target, "live": live}
    if tgt_idx == cur_idx and state["phase"] == "active":
        return 0, {"action": "noop_already_at_target", "stage": state["stage"]}

    can_lower_max = _can_safely_lower_max(live, prof["max"])
    if not dry_run:
        if can_lower_max:
            after = host.set_properties(high=prof["high"], max_bytes=prof["max"], order="rollback")
            if after.get("max_deferred"):
                can_lower_max = False
        else:
            host.set_properties(high=prof["high"], order="rollback")
        state["freeze_until"] = (now + timedelta(seconds=FREEZE_AFTER_EMERGENCY_S)).isoformat()
        if can_lower_max:
            state["stage"] = target
            state["phase"] = "active"
            state["drain_target_stage"] = None
        else:
            state["phase"] = "draining"
            state["drain_target_stage"] = target
        state["stage_entered_at"] = now.isoformat()
        state["last_decision"] = "manual_rollback"
        _atomic_write_text(ramp_dir / "state.json", json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        _append_event(ramp_dir, {"ts": now.isoformat(), "action": "manual_rollback", "target": target,
                                 "draining": not can_lower_max})
    return 0, {"action": "manual_rollback", "target": target, "draining": not can_lower_max}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Автономный контроллер разгона hw-run-jobs.slice (S0–S2).")
    parser.add_argument("cmd", nargs="?", default="tick", choices=("tick", "status", "report", "rollback"))
    parser.add_argument("--ramp-dir", default=str(default_ramp_dir()))
    parser.add_argument("--sample-dir", default=str(default_sample_dir()))
    parser.add_argument("--permit-dir", default=str(default_permit_dir()))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--to", default="S0", choices=STAGE_ORDER)
    args = parser.parse_args(argv)

    ramp_dir = Path(args.ramp_dir)
    sample_dir = Path(args.sample_dir)
    permit_dir = Path(args.permit_dir)
    host = SystemdUserHost()
    now = datetime.now(UTC)

    if args.cmd == "status":
        state = load_state(ramp_dir, now)
        out = {
            "state": state,
            "live_jobs_limits": host.read_jobs_limits(),
            "live_ancestor_limits": host.read_ancestor_limits(),
            "burst_blocker": burst_blocker(host=host),
            "quiet_hours": is_quiet_hours(now),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "report":
        report_path = ramp_dir / "morning_report.md"
        if report_path.is_file():
            print(report_path.read_text(encoding="utf-8"))
        else:
            state = load_state(ramp_dir, now)
            entered = _parse_ts(state.get("stage_entered_at")) or (now - timedelta(hours=1))
            samples = load_samples(sample_dir, entered, now)
            verdict = evaluate_soak_window(samples, required_active=SOAK_INTERVALS.get(state["stage"], 1))
            print(json.dumps({"state": state, "soak": verdict}, ensure_ascii=False, indent=2))
        return 0

    with RampLock(ramp_dir / ".lock") as locked:
        if not locked:
            print("hw-capacity-ramp: lock busy", file=sys.stderr)
            return 3
        if args.cmd == "rollback":
            rc, payload = manual_rollback(target=args.to, ramp_dir=ramp_dir, host=host, now=now, dry_run=args.dry_run)
            print(json.dumps(payload, ensure_ascii=False))
            return rc

        res = step(ramp_dir=ramp_dir, sample_dir=sample_dir, permit_dir=permit_dir,
                   host=host, now=now, dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    sys.exit(main())
