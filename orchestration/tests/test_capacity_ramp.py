"""Тесты автономного user-level контроллера разгона hw-run-jobs.slice (S0–S2)."""
from __future__ import annotations

import errno
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import capacity_ramp as cr  # noqa: E402

GIB = cr.GIB
MIB = cr.MIB
UTC = timezone.utc
T0 = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)  # 11:00 Paris (daytime)


class FakeHost:
    def __init__(
        self,
        *,
        jobs_exists: bool | None = True,
        jobs_current: int | None = 4 * GIB,
        jobs_high: int | None = 10 * GIB,
        jobs_max: int | None = 12 * GIB,
        jobs_high_ok: bool = True,
        jobs_max_ok: bool = True,
        anc_exists: bool | None = True,
        anc_current: int | None = 28 * GIB,
        anc_high: int | None = 44 * GIB,
        anc_max: int | None = 48 * GIB,
        burst_timer: bool = False,
        worker_elevated: bool = False,
    ) -> None:
        self.jobs_exists = jobs_exists
        self.jobs_current = jobs_current
        self.jobs_high = jobs_high
        self.jobs_max = jobs_max
        self.jobs_high_ok = jobs_high_ok
        self.jobs_max_ok = jobs_max_ok
        self.anc_exists = anc_exists
        self.anc_current = anc_current
        self.anc_high = anc_high
        self.anc_max = anc_max
        self.burst_timer = burst_timer
        self.worker_elevated = worker_elevated
        self.calls: list[dict[str, Any]] = []

    def read_jobs_limits(self) -> dict[str, Any]:
        return {
            "exists": self.jobs_exists,
            "current": self.jobs_current,
            "high": self.jobs_high,
            "max": self.jobs_max,
            "high_ok": self.jobs_high_ok,
            "max_ok": self.jobs_max_ok,
        }

    def read_ancestor_limits(self) -> dict[str, Any]:
        return {
            "exists": self.anc_exists,
            "current": self.anc_current,
            "high": self.anc_high,
            "max": self.anc_max,
        }

    def has_active_burst_timer(self) -> bool:
        return self.burst_timer

    def worker_limits_elevated(self) -> bool:
        return self.worker_elevated

    def set_properties(
        self,
        *,
        high: int | None = None,
        max_bytes: int | None = None,
        order: str = "promote",
    ) -> dict[str, Any]:
        self.calls.append({"high": high, "max_bytes": max_bytes, "order": order})
        if max_bytes is not None:
            self.jobs_max = max_bytes
        if high is not None:
            self.jobs_high = high
        return self.read_jobs_limits()


def _make_sample(
    ts: datetime,
    *,
    active: bool = True,
    boot_id: str = "11111111-2222-3333-4444-555555555555",
    jobs_ino: int | None = 21435,
    anc_ino: int = 997,
    avail_mib: int = 20 * 1024,
    anc_cur_gib: float = 30.0,
    anc_high_gib: float | None = 44.0,
    orca_cpu_psi: float = 3.0,
    mem_psi_full: float = 0.0,
    d_oom_worker: int | None = 0,
    d_oom_jobs: int | None = 0,
    d_oom_anc: int | None = 0,
    d_pswpin: int | None = 0,
    d_pswpout: int | None = 0,
    waiting_raw: int = 0,
    waiting_alive: int = 0,
) -> dict[str, Any]:
    return {
        "schema": 3,
        "ts_utc": ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "boot_id": boot_id,
        "mem": {"available_kib": avail_mib * 1024, "swap_total_kib": 8 * 1024**2, "swap_free_kib": 8 * 1024**2},
        "psi": {
            "cpu": {"some": {"avg10": 1.0, "avg60": 1.0}, "full": {"avg10": 0.0, "avg60": 0.0}},
            "memory": {"some": {"avg10": mem_psi_full, "avg60": mem_psi_full},
                       "full": {"avg10": mem_psi_full, "avg60": mem_psi_full}},
        },
        "vmstat": {"pswpin": 10, "pswpout": 20, "d_pswpin": d_pswpin, "d_pswpout": d_pswpout},
        "groups": {
            "orca-worker.service": {
                "present": True,
                "inode": 101,
                "d_memory_events_oom_kill": d_oom_worker,
                "psi": {"cpu": {"some": {"avg10": orca_cpu_psi, "avg60": orca_cpu_psi}}, "memory": None},
            },
            "hw-run-jobs.slice": None if jobs_ino is None else {
                "present": True,
                "inode": jobs_ino,
                "d_memory_events_oom_kill": d_oom_jobs,
            },
        },
        "ancestors": {
            "user_slice": {
                "present": True,
                "inode": anc_ino,
                "memory_current": int(anc_cur_gib * GIB),
                "memory_high": None if anc_high_gib is None else int(anc_high_gib * GIB),
                "memory_max": 48 * GIB,
                "d_memory_events_oom_kill": d_oom_anc,
            }
        },
        "hw_run": {"jobs_running": 1 if active else 0, "jobs_unreadable": 0, "scopes": 1 if active else 0, "jobs_stale": 0},
        "jobs_detail": {"running": 1 if active else 0, "starting": 0},
        "hw_permit": {"waiting": waiting_raw},
        "permit_waiting_alive": waiting_alive,
    }


def _write_samples(sample_dir: Path, rows: list[dict[str, Any]]) -> None:
    sample_dir.mkdir(parents=True, exist_ok=True)
    by_day: dict[str, list[str]] = {}
    for row in rows:
        day = row["ts_utc"][:10].replace("-", "")
        by_day.setdefault(day, []).append(json.dumps(row))
    for day, lines in by_day.items():
        (sample_dir / f"samples-{day}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _env(tmp_path: Path) -> dict[str, Path]:
    return {
        "ramp_dir": tmp_path / "ramp",
        "sample_dir": tmp_path / "samples",
        "permit_dir": tmp_path / "permit",
        "burst_path": tmp_path / "burst" / "lease.json",
    }


def test_bootstrap_s0_to_s1_requires_expanded_ancestor_and_fresh_sample(tmp_path: Path) -> None:
    env = _env(tmp_path)
    _write_samples(env["sample_dir"], [_make_sample(T0)])

    low_host = FakeHost(anc_high=35 * GIB)
    res = cr.step(host=low_host, now=T0, **env)
    assert res["action"] == "blocked_ancestor_too_low"
    assert res["state"]["stage"] == "S0" and not low_host.calls

    blind_host = FakeHost(anc_current=None, anc_high=None)
    res = cr.step(host=blind_host, now=T0, **env)
    assert res["action"] == "blocked_ancestor_unreadable" and not blind_host.calls

    good_host = FakeHost(anc_high=44 * GIB)
    res = cr.step(host=good_host, now=T0 + timedelta(minutes=20), **env)
    assert res["action"] == "blocked_no_fresh_sample" and not good_host.calls

    res = cr.step(host=good_host, now=T0 + timedelta(minutes=1), **env)
    assert res["action"] == "promoted_S0_to_S1"
    assert res["state"]["stage"] == "S1"
    assert good_host.calls == [{"high": 14 * GIB, "max_bytes": 18 * GIB, "order": "promote"}]


def test_blockers_hold_real_burst_boottime_and_eacces_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    _write_samples(env["sample_dir"], [_make_sample(T0)])
    host = FakeHost()

    env["ramp_dir"].mkdir(parents=True, exist_ok=True)
    (env["ramp_dir"] / "HOLD").write_text("pause\n", encoding="utf-8")
    assert cr.step(host=host, now=T0, **env)["action"] == "blocked_hold"
    (env["ramp_dir"] / "HOLD").unlink()

    # Реальная схема hw_memory_burst.py: phase + cooldown по CLOCK_BOOTTIME
    env["burst_path"].parent.mkdir(parents=True, exist_ok=True)
    for phase in ("applying", "active", "draining", "drift", "stale", "weird"):
        env["burst_path"].write_text(json.dumps({"phase": phase, "cooldown": 0}), encoding="utf-8")
        assert cr.step(host=host, now=T0, boot_clock=lambda: 5000, **env)["action"] == "blocked_burst", phase

    # restored без cooldown -> fail-closed
    env["burst_path"].write_text(json.dumps({"phase": "restored"}), encoding="utf-8")
    assert cr.step(host=host, now=T0, boot_clock=lambda: 5000, **env)["action"] == "blocked_burst"

    # restored с будущим CLOCK_BOOTTIME cooldown -> блокирует
    env["burst_path"].write_text(json.dumps({"phase": "restored", "cooldown": 5500}), encoding="utf-8")
    assert cr.step(host=host, now=T0, boot_clock=lambda: 5000, **env)["action"] == "blocked_burst"

    # Имитируем EACCES на root-каталоге 0700 /run/hw-memory-burst
    real_open = os.open

    def deny_lease(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path) == env["burst_path"]:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_lease)
    # Активный таймер или повышенные лимиты orca-worker -> блокирует
    assert cr.burst_blocker(env["burst_path"], now_epoch=T0.timestamp(), host=FakeHost(burst_timer=True)) == "burst_timer_active"
    assert cr.burst_blocker(env["burst_path"], now_epoch=T0.timestamp(), host=FakeHost(worker_elevated=True)) == "burst_worker_elevated"
    # Недавняя активность каталога (< 15 мин) -> блокирует
    os.utime(env["burst_path"].parent, (T0.timestamp() - 300, T0.timestamp() - 300))
    assert cr.burst_blocker(env["burst_path"], now_epoch=T0.timestamp(), host=FakeHost()) == "burst_recent_activity_cooldown"
    # Таймер остановлен, лимиты штатные, с последнего изменения > 15 мин -> пропуск
    os.utime(env["burst_path"].parent, (T0.timestamp() - 1000, T0.timestamp() - 1000))
    assert cr.burst_blocker(env["burst_path"], now_epoch=T0.timestamp(), host=FakeHost()) is None
    monkeypatch.undo()

    # После истечения CLOCK_BOOTTIME cooldown -> повышение разрешено
    env["burst_path"].write_text(json.dumps({"phase": "restored", "cooldown": 4999}), encoding="utf-8")
    assert cr.step(host=host, now=T0, boot_clock=lambda: 5000, **env)["action"] == "promoted_S0_to_S1"


def test_s1_to_s2_requires_144_unique_active_intervals_and_fresh_sample(tmp_path: Path) -> None:
    env = _env(tmp_path)
    host = FakeHost(jobs_high=14 * GIB, jobs_max=18 * GIB)
    _write_samples(env["sample_dir"], [_make_sample(T0)])
    assert cr.step(host=host, now=T0, **env)["action"] == "promoted_S0_to_S1"
    host.calls.clear()

    # 144 копии одного и того же ts_utc НЕ проходят (1 уникальный интервал!)
    dups = [_make_sample(T0 + timedelta(minutes=5), active=True) for _ in range(144)]
    _write_samples(env["sample_dir"], dups)
    res = cr.step(host=host, now=T0 + timedelta(minutes=6), **env)
    assert res["action"] == "hold_soak" and res["detail"]["active_intervals"] == 1

    # Мёртвые/непроверенные hw_permit.waiting (без permit_waiting_alive) НЕ считаются активностью
    dead_wait = [_make_sample(T0 + timedelta(minutes=5 * i), active=False, waiting_raw=3, waiting_alive=0) for i in range(150)]
    _write_samples(env["sample_dir"], dead_wait)
    res = cr.step(host=host, now=T0 + timedelta(minutes=5 * 149), **env)
    assert res["action"] == "hold_soak" and res["detail"]["active_intervals"] == 0

    # 144 уникальных активных интервала, НО последний снимок устарел (>15 мин) -> блокируется!
    rows = [_make_sample(T0 + timedelta(minutes=5 * i), active=True) for i in range(144)]
    _write_samples(env["sample_dir"], rows)
    stale_now = T0 + timedelta(minutes=5 * 143 + 30)
    assert cr.step(host=host, now=stale_now, **env)["action"] == "blocked_no_fresh_sample" and not host.calls

    # Тот же ряд со свежим now -> S1 -> S2 (16G/20G)
    fresh_now = T0 + timedelta(minutes=5 * 143 + 1)
    res = cr.step(host=host, now=fresh_now, **env)
    assert res["action"] == "promoted_S1_to_S2"
    assert res["state"]["stage"] == "S2"
    assert host.calls == [{"high": 16 * GIB, "max_bytes": 20 * GIB, "order": "promote"}]


def test_soak_fail_closed_on_missing_metrics_gap_boot_inode_and_swap_thrash() -> None:
    def _series(n: int = 144, **override: Any) -> list[dict[str, Any]]:
        rows = [_make_sample(T0 + timedelta(minutes=5 * i), **override) for i in range(n)]
        for r in rows:
            r["_ts"] = cr._parse_ts(r["ts_utc"])
        return rows

    assert cr.evaluate_soak_window(_series(144), 144)["ok"] is True

    # Строгий fail-closed на КАЖДОЙ отсутствующей метрике (замечание #4 sol-pi)
    assert cr.evaluate_soak_window(_series(144, d_oom_jobs=None), 144)["reason"] == "unknown_oom_metric"
    assert cr.evaluate_soak_window(_series(144, d_oom_worker=None), 144)["reason"] == "unknown_oom_metric"
    assert cr.evaluate_soak_window(_series(144, d_oom_anc=None), 144)["reason"] == "unknown_oom_metric"
    assert cr.evaluate_soak_window(_series(144, anc_high_gib=None), 144)["reason"] == "unknown_ancestor_user_slice"
    assert cr.evaluate_soak_window(_series(144, d_pswpin=None), 144)["reason"] == "unknown_vmstat_delta"

    # Разрыв >15 мин, смена boot_id и смена inode user_slice обрезают хвост
    gapped = _series(144)
    for r in gapped[72:]:
        r["_ts"] = r["_ts"] + timedelta(minutes=20)
    assert cr.evaluate_soak_window(gapped, 144)["ok"] is False

    rebooted = _series(144)
    for r in rebooted[100:]:
        r["boot_id"] = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert cr.evaluate_soak_window(rebooted, 144)["ok"] is False

    new_ino = _series(144)
    for r in new_ino[100:]:
        r["ancestors"]["user_slice"]["inode"] = 1001
    assert cr.evaluate_soak_window(new_ino, 144)["ok"] is False

    # 3 подряд интервала своп-трэшинга блокируют
    thrash = _series(144)
    for r in thrash[10:13]:
        r["vmstat"]["d_pswpin"] = 4
        r["psi"]["memory"]["full"]["avg60"] = 0.6
    assert cr.evaluate_soak_window(thrash, 144)["reason"] == "swap_thrash_streak:3"


def test_rollback_never_lowers_max_when_current_unreadable_and_persists_state_before_report(tmp_path: Path) -> None:
    env = _env(tmp_path)
    env["ramp_dir"].mkdir(parents=True, exist_ok=True)
    (env["ramp_dir"] / "state.json").write_text(json.dumps({
        "schema": 1, "phase": "active", "stage": "S2",
        "stage_entered_at": T0.isoformat(), "started_at": T0.isoformat(),
        "freeze_until": None, "drain_target_stage": None, "last_emergency_sample_ts": None,
        "last_decision": "promoted_S1_to_S2", "last_checked_at": None, "pending_morning_report": False,
    }), encoding="utf-8")
    # Невалидная JSON-строка `[]` в waits.jsonl НЕ должна ломать сохранение состояния (замечание #5 sol-pi)
    env["permit_dir"].mkdir(parents=True, exist_ok=True)
    (env["permit_dir"] / "waits.jsonl").write_text("[]\n", encoding="utf-8")

    # Cgroup существует (exists=True), но memory.current=None (ошибка чтения) -> НИКОГДА не снижать MemoryMax!
    host = FakeHost(jobs_exists=True, jobs_current=None, jobs_high=16 * GIB, jobs_max=20 * GIB)
    _write_samples(env["sample_dir"], [_make_sample(T0, d_oom_worker=1)])
    res = cr.step(host=host, now=T0, **env)
    assert res["action"] == "emergency_drain_started"
    assert host.calls == [{"high": 14 * GIB, "max_bytes": None, "order": "rollback"}]
    assert host.jobs_max == 20 * GIB
    # Состояние записано на диск атомарно несмотря на `[]` в waits.jsonl
    saved = json.loads((env["ramp_dir"] / "state.json").read_text(encoding="utf-8"))
    assert saved["phase"] == "draining" and saved["last_emergency_sample_ts"] == T0.strftime("%Y-%m-%dT%H:%M:%SZ")

    # Пока current нечитаем, drain_completed НЕ происходит
    host.calls.clear()
    assert cr.step(host=host, now=T0 + timedelta(minutes=5), **env)["action"] == "draining_wait"
    assert not host.calls

    # Когда current подтверждён <= 17G (12G), drain завершается с order="rollback" (MemoryHigh -> MemoryMax)
    host.jobs_current = 12 * GIB
    res = cr.step(host=host, now=T0 + timedelta(minutes=10), **env)
    assert res["action"] == "drain_completed"
    assert res["state"]["stage"] == "S1"
    assert host.calls == [{"high": 14 * GIB, "max_bytes": 18 * GIB, "order": "rollback"}]


def test_manual_rollback_refuses_promotion_and_live_limit_increase(tmp_path: Path) -> None:
    env = _env(tmp_path)
    host = FakeHost(jobs_current=4 * GIB, jobs_high=10 * GIB, jobs_max=12 * GIB)
    # Из S0 нельзя откатиться «вверх» в S2 (замечание #2 sol-pi)
    rc, payload = cr.manual_rollback(target="S2", ramp_dir=env["ramp_dir"], host=host, now=T0)
    assert rc == 2 and payload["error"] == "rollback_cannot_promote"
    assert not host.calls

    # Если живые лимиты уже ниже цели (10/12G), откат из S2 в S1 (14/18G) отказан
    env["ramp_dir"].mkdir(parents=True, exist_ok=True)
    (env["ramp_dir"] / "state.json").write_text(json.dumps({
        "schema": 1, "phase": "active", "stage": "S2",
        "stage_entered_at": T0.isoformat(), "started_at": T0.isoformat(),
        "freeze_until": None, "drain_target_stage": None, "last_emergency_sample_ts": None,
        "last_decision": "promoted_S1_to_S2", "last_checked_at": None, "pending_morning_report": False,
    }), encoding="utf-8")
    rc, payload = cr.manual_rollback(target="S1", ramp_dir=env["ramp_dir"], host=host, now=T0)
    assert rc == 2 and payload["error"] == "rollback_cannot_raise_live_limits"
    assert not host.calls

    # Настоящее понижение S2 (16/20G) -> S0 (10/12G) проходит с order="rollback"
    host2 = FakeHost(jobs_current=4 * GIB, jobs_high=16 * GIB, jobs_max=20 * GIB)
    rc, payload = cr.manual_rollback(target="S0", ramp_dir=env["ramp_dir"], host=host2, now=T0)
    assert rc == 0 and payload == {"action": "manual_rollback", "target": "S0", "draining": False}
    assert host2.calls == [{"high": 10 * GIB, "max_bytes": 12 * GIB, "order": "rollback"}]


def test_systemd_user_host_applies_high_before_max_on_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверка реального SystemdUserHost: на rollback сначала MemoryHigh, затем MemoryMax, по отдельным вызовам."""
    uid = os.getuid()
    cg = tmp_path / "cg"
    d = cg / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service" / "hw.slice" / "hw-run.slice" / cr.UNIT
    d.mkdir(parents=True)
    (d / "memory.current").write_text(str(5 * GIB))
    (d / "memory.high").write_text(str(16 * GIB))
    (d / "memory.max").write_text(str(20 * GIB))

    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        seen.append(cmd)
        prop = cmd[-1]
        k, v = prop.split("=", 1)
        if k == "MemoryHigh":
            (d / "memory.high").write_text(v)
        elif k == "MemoryMax":
            (d / "memory.max").write_text(v)

        class _R:
            returncode = 0
        return _R()

    monkeypatch.setattr(cr.subprocess, "run", fake_run)
    host = cr.SystemdUserHost(cgroup_root=cg, uid=uid)
    host.set_properties(high=14 * GIB, max_bytes=18 * GIB, order="rollback")
    assert [c[-1] for c in seen] == [f"MemoryHigh={14 * GIB}", f"MemoryMax={18 * GIB}"]

    seen.clear()
    host.set_properties(high=16 * GIB, max_bytes=20 * GIB, order="promote")
    assert [c[-1] for c in seen] == [f"MemoryMax={20 * GIB}", f"MemoryHigh={16 * GIB}"]


def test_s2_to_completed_and_emergency_guard_24x7_with_dedup(tmp_path: Path) -> None:
    env = _env(tmp_path)
    host = FakeHost(jobs_current=5 * GIB, jobs_high=16 * GIB, jobs_max=20 * GIB)
    env["ramp_dir"].mkdir(parents=True, exist_ok=True)
    (env["ramp_dir"] / "state.json").write_text(json.dumps({
        "schema": 1, "phase": "active", "stage": "S2",
        "stage_entered_at": T0.isoformat(), "started_at": T0.isoformat(),
        "freeze_until": None, "drain_target_stage": None, "last_emergency_sample_ts": None,
        "last_decision": "promoted_S1_to_S2", "last_checked_at": None, "pending_morning_report": False,
    }), encoding="utf-8")

    env["permit_dir"].mkdir(parents=True, exist_ok=True)
    (env["permit_dir"] / "waits.jsonl").write_text(
        json.dumps({"ts": (T0 + timedelta(hours=1)).isoformat(), "kind": "lane", "waited_s": 42,
                    "granted": True, "reasons": {"cgroup_memory": 30, "cpu_psi": 12}}) + "\n",
        encoding="utf-8",
    )

    rows = [_make_sample(T0 + timedelta(minutes=5 * i), active=True) for i in range(288)]
    _write_samples(env["sample_dir"], rows)
    t_done = T0 + timedelta(minutes=5 * 287)
    res = cr.step(host=host, now=t_done, **env)
    assert res["action"] == "completed_S2"
    assert res["state"]["phase"] == "completed"
    report = (env["ramp_dir"] / "morning_report.md").read_text(encoding="utf-8")
    assert "cgroup_memory" in report and "30" in report and "S2" in report

    # В фазе completed обычные тики ничего не повышают
    t_next = t_done + timedelta(minutes=5)
    rows.append(_make_sample(t_next))
    _write_samples(env["sample_dir"], rows)
    assert cr.step(host=host, now=t_next, **env)["action"] == "noop_completed"

    # Аварийный OOM ночью в фазе completed откатывает S2 -> S1 с order="rollback"
    t_night = datetime(2026, 12, 31, 2, 0, tzinfo=UTC)  # 03:00 Paris
    assert cr.is_quiet_hours(t_night) is True
    _write_samples(env["sample_dir"], [_make_sample(t_night, d_oom_jobs=1)])
    res = cr.step(host=host, now=t_night, **env)
    assert res["action"] == "emergency_rollback"
    assert res["state"]["stage"] == "S1"
    assert host.calls == [{"high": 14 * GIB, "max_bytes": 18 * GIB, "order": "rollback"}]

    # Повторный тик на том же аварийном снимке НЕ откатывает второй раз
    host.calls.clear()
    assert cr.step(host=host, now=t_night + timedelta(seconds=30), **env)["action"] == "blocked_freeze"
    assert res["state"]["stage"] == "S1" and not host.calls


def test_r2_regression_recheck_current_unreadable_limits_empty_show_missing_jobs_and_atomic_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Регрессии всех 5 находок R2 sol-pi."""
    uid = os.getuid()
    cg = tmp_path / "cg"
    d = cg / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service" / "hw.slice" / "hw-run.slice" / cr.UNIT
    d.mkdir(parents=True)
    (d / "memory.current").write_text(str(5 * GIB))
    (d / "memory.high").write_text(str(16 * GIB))
    (d / "memory.max").write_text(str(20 * GIB))

    # 1. Если после MemoryHigh файл memory.current стал нечитаем — MemoryMax НЕ отправляется!
    seen: list[str] = []

    def fake_run_corrupt_current(cmd: list[str], **kwargs: Any) -> Any:
        prop = cmd[-1]
        seen.append(prop)
        k, v = prop.split("=", 1)
        if k == "MemoryHigh":
            (d / "memory.high").write_text(v)
            (d / "memory.current").unlink()  # current стал нечитаемым между High и Max

        class _R:
            returncode = 0
        return _R()

    monkeypatch.setattr(cr.subprocess, "run", fake_run_corrupt_current)
    real_host = cr.SystemdUserHost(cgroup_root=cg, uid=uid)
    out = real_host.set_properties(high=14 * GIB, max_bytes=18 * GIB, order="rollback")
    assert seen == [f"MemoryHigh={14 * GIB}"]
    assert out["max_deferred"] is True
    assert (d / "memory.max").read_text().strip() == str(20 * GIB)

    # 2. Ручной rollback при существующей cgroup и нечитаемом memory.high возвращает 2 (fail-closed)
    env = _env(tmp_path)
    env["ramp_dir"].mkdir(parents=True, exist_ok=True)
    (env["ramp_dir"] / "state.json").write_text(json.dumps({
        "schema": 1, "phase": "active", "stage": "S2",
        "stage_entered_at": T0.isoformat(), "started_at": T0.isoformat(),
        "freeze_until": None, "drain_target_stage": None, "last_emergency_sample_ts": None,
        "last_decision": "promoted_S1_to_S2", "last_checked_at": None, "pending_morning_report": False,
    }), encoding="utf-8")
    unreadable_host = FakeHost(jobs_exists=True, jobs_high=None, jobs_high_ok=False)
    rc, payload = cr.manual_rollback(target="S1", ramp_dir=env["ramp_dir"], host=unreadable_host, now=T0, dry_run=True)
    assert rc == 2 and payload["error"] == "rollback_live_limits_unreadable"

    # 3. Пустой успешный `systemctl show` в worker_limits_elevated() -> fail-closed True (блокирует)
    class _EmptyOk:
        returncode = 0
        stdout = ""

    monkeypatch.setattr(cr.subprocess, "run", lambda *a, **kw: _EmptyOk())
    assert real_host.worker_limits_elevated() is True

    # 4a. Отсутствующий ключ hw-run-jobs.slice в groups (или None при живых заданиях) НЕ проходит soak
    rows = [_make_sample(T0 + timedelta(minutes=5 * i), active=True) for i in range(144)]
    for r in rows:
        r["_ts"] = cr._parse_ts(r["ts_utc"])
        del r["groups"]["hw-run-jobs.slice"]
    assert cr.evaluate_soak_window(rows, 144)["reason"] == "unknown_oom_metric"

    rows_none_active = [_make_sample(T0 + timedelta(minutes=5 * i), active=True, jobs_ino=None) for i in range(144)]
    for r in rows_none_active:
        r["_ts"] = cr._parse_ts(r["ts_utc"])
    assert cr.evaluate_soak_window(rows_none_active, 144)["reason"] == "unknown_oom_metric"

    # 4b. S0->S1 bootstrap отказывает без OOM/vmstat-дельт, при отрицательных дельтах и невалидном boot_id
    env2 = _env(tmp_path / "b")
    _write_samples(env2["sample_dir"], [_make_sample(T0, boot_id="not a boot id")])
    assert cr.step(host=FakeHost(), now=T0, **env2)["action"] == "blocked_bootstrap_unknown_boot_id"
    _write_samples(env2["sample_dir"], [_make_sample(T0, d_oom_worker=None)])
    assert cr.step(host=FakeHost(), now=T0, **env2)["action"] == "blocked_bootstrap_oom_metric"
    _write_samples(env2["sample_dir"], [_make_sample(T0, d_oom_worker=-1)])
    assert cr.step(host=FakeHost(), now=T0, **env2)["action"] == "blocked_bootstrap_oom_metric"
    _write_samples(env2["sample_dir"], [_make_sample(T0, d_pswpin=None)])
    assert cr.step(host=FakeHost(), now=T0, **env2)["action"] == "blocked_bootstrap_vmstat_delta"
    _write_samples(env2["sample_dir"], [_make_sample(T0, d_pswpin=-2)])
    assert cr.step(host=FakeHost(), now=T0, **env2)["action"] == "blocked_bootstrap_vmstat_delta"

    # 5. _append_event атомарен и ротирует файл при достижении порога вместо тихой потери истории
    ev_dir = tmp_path / "ev"
    cr._append_event(ev_dir, {"action": "first"})
    before = (ev_dir / "events.jsonl").read_text(encoding="utf-8")

    monkeypatch.setattr(cr, "EVENTS_ROTATE_BYTES", len(before))
    cr._append_event(ev_dir, {"action": "after_rotate"})
    assert (ev_dir / "events.jsonl.1").read_text(encoding="utf-8") == before
    assert json.loads((ev_dir / "events.jsonl").read_text(encoding="utf-8"))["action"] == "after_rotate"
    # Нечитаемый файл (000) на пороге ротации ДОЛЖЕН дать OSError и не затирать events.jsonl.1
    monkeypatch.setattr(cr, "EVENTS_ROTATE_BYTES", len(before))
    unreadable_ev = ev_dir / "events.jsonl"
    unreadable_ev.write_text(before, encoding="utf-8")
    backup_before = (ev_dir / "events.jsonl.1").read_text(encoding="utf-8")
    os.chmod(unreadable_ev, 0o000)
    try:
        with pytest.raises(OSError):
            cr._append_event(ev_dir, {"action": "should_fail"})
        assert (ev_dir / "events.jsonl.1").read_text(encoding="utf-8") == backup_before
    finally:
        os.chmod(unreadable_ev, 0o600)
    monkeypatch.setattr(cr, "EVENTS_ROTATE_BYTES", 16 * MIB)

    before2 = (ev_dir / "events.jsonl").read_text(encoding="utf-8")

    def boom_replace(_src: Any, _dst: Any) -> None:
        raise OSError("simulated disk error")

    monkeypatch.setattr(os, "replace", boom_replace)
    with pytest.raises(OSError):
        cr._append_event(ev_dir, {"action": "second"})
    assert (ev_dir / "events.jsonl").read_text(encoding="utf-8") == before2
