"""Тесты сторожа лимитов Orca и keyring (hw_quota_watchdog).

Снимок Orca, busctl и сток подменены; время — подставные метки Paris.
Только внешнее поведение: факты на входе → тревоги/состояние на выходе.
Ревью job-20261229T154504: гистерезис по каждому симптому, отдельная очередь
уведомления о восстановлении, отказ доставки не молчит, укрепление состояния,
контракт свежести против настоящего limits.normalize.
Ревью job-20261229T160935-7b80cf (круг 2): обязательство восстановления переживает
смену симптома и разовый миг, тревога строится только по подтверждённым порогом
симптомам, FIFO в месте состояния не блокирует такт, сырой вывод orca не утекает
в журнал, ожидание замка ограничено сроком программы, часы свежести — read_at снимка.
Ревью job-20261229T182739-28a846 (круг 3, п.4): ожидание замка состояния не выходит
за рубеж дедлайна — сон укорочен до остатка и сверен после сна (подставные часы).
"""

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_duties  # noqa: E402
import hw_quota_watchdog as wd  # noqa: E402
import limits  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
# 12:00 и 23:00 Europe/Paris одного дня — вне и внутри окна тишины.
DAY = datetime(2026, 12, 30, 12, 0, tzinfo=PARIS).timestamp()
NIGHT = datetime(2026, 12, 30, 23, 0, tzinfo=PARIS).timestamp()
MORNING = datetime(2026, 12, 31, 8, 0, tzinfo=PARIS).timestamp()

FRESH = "2026-12-31T12:00:00+00:00"      # позже всех подставных моментов: возраст отрицательный
STALE = "2026-12-30T09:00:00+00:00"      # за два часа до DAY: старше limits.MAX_AGE


def snapshot_of(providers, updated=FRESH, available=True):
    """Подменный снимок: перечисленные провайдеры активны и свежи, остальных нет."""
    return {"available": available, "accounts": [
        {"provider": p, "active": True, "status": None,
         "windows": [{"window": "session"}], "updated_at": updated}
        for p in providers]}


HEALTHY = snapshot_of(wd.TRACKED)
# A: нет antigravity; A+B: нет antigravity и claude — для последовательностей ревью п.5.
A = snapshot_of(("claude", "codex", "cursor"))
AB = snapshot_of(("codex", "cursor"))
B = snapshot_of(("antigravity", "codex", "cursor"))


@pytest.fixture(autouse=False)
def calls(monkeypatch, tmp_path):
    """Снимок здоров, keyring разблокирован, доставка записывает успехи, состояние своё."""
    calls = {"messages": [], "result": True, "state_dir": tmp_path / "state"}

    def fake_deliver(text, sink=None, deadline=None):
        if calls["result"]:
            calls["messages"].append(text)
        return calls["result"]

    monkeypatch.setattr(wd, "deliver", fake_deliver)
    monkeypatch.setattr(wd, "probe_keyring", lambda: "unlocked")
    monkeypatch.setattr(wd.limits, "snapshot", lambda *, cache=True: HEALTHY)
    monkeypatch.setattr(hw_duties, "deliver_sink",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("сток не подменён")))
    return calls


def set_snapshot(monkeypatch, data):
    monkeypatch.setattr(wd.limits, "snapshot", lambda *, cache=True: data)


def tick(calls, now=DAY, **kwargs):
    return wd.tick(now=now, state_dir=calls["state_dir"], **kwargs)


def state_path_of(calls):
    return calls["state_dir"] / "hw-run" / "quota-watchdog" / "state.json"


def state(calls):
    path = state_path_of(calls)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert (path.stat().st_mode & 0o777) == 0o600
    return data


def fresh_state():
    return {"streaks": {}, "alerted": [], "pending": [], "pending_recovery": False,
            "incident_alerted": False}


# --- круг 2, п.4: обязательство восстановления переживает смену симптома -------------------------


def test_symptom_switch_then_health_still_notifies_recovery(calls, monkeypatch):
    # A -> A -> B -> healthy: тревога была, симптом сменился — выздоровление всё равно уведомляется
    set_snapshot(monkeypatch, A)
    assert tick(calls)["outcome"] == "streak"
    assert tick(calls)["outcome"] == "alert_sent"
    set_snapshot(monkeypatch, B)
    assert tick(calls)["outcome"] == "streak"            # миг B: эпизод сбоя ещё жив
    assert state(calls)["incident_alerted"] is True
    set_snapshot(monkeypatch, HEALTHY)
    result = tick(calls)
    assert result["outcome"] == "recovery_sent"
    assert "восстановились" in calls["messages"][-1]
    assert len(calls["messages"]) == 2
    assert state(calls) == fresh_state()


def test_transient_symptom_keeps_pending_recovery(calls, monkeypatch):
    # отложенное уведомление о выздоровлении переживает разовый миг нового симптома:
    # гасится только доставкой или новой доставленной тревогой
    set_snapshot(monkeypatch, A)
    tick(calls)
    tick(calls)                                          # тревога по A
    set_snapshot(monkeypatch, HEALTHY)
    calls["result"] = False
    assert tick(calls)["outcome"] == "recovery_failed"   # уведомление встало в очередь
    set_snapshot(monkeypatch, B)
    calls["result"] = True
    assert tick(calls)["outcome"] == "streak"            # миг B: очередь жива
    assert state(calls)["pending_recovery"] is True
    set_snapshot(monkeypatch, HEALTHY)
    assert tick(calls)["outcome"] == "recovery_sent"
    assert "восстановились" in calls["messages"][-1]


def test_new_confirmed_alert_supersedes_pending_recovery(calls, monkeypatch):
    # B доходит до порога и доставляется — новая тревога поглощает отложенное выздоровление
    set_snapshot(monkeypatch, A)
    tick(calls)
    tick(calls)                                          # тревога по A
    set_snapshot(monkeypatch, HEALTHY)
    calls["result"] = False
    assert tick(calls)["outcome"] == "recovery_failed"   # уведомление в очереди
    set_snapshot(monkeypatch, B)
    calls["result"] = True
    tick(calls)                                          # миг B
    result = tick(calls)                                 # B подтверждён — новая тревога
    assert result["outcome"] == "alert_sent"
    assert state(calls)["pending_recovery"] is False
    assert state(calls)["incident_alerted"] is True


# --- круг 2, п.5: тревога только по подтверждённым порогом симптомам ----------------------------


def test_alert_includes_only_threshold_qualified_symptoms(calls, monkeypatch):
    # A -> A+B -> A: тревога только по A; 1-тактовый B не в тексте и не в alerted
    set_snapshot(monkeypatch, A)
    assert tick(calls)["outcome"] == "streak"
    set_snapshot(monkeypatch, AB)
    assert tick(calls)["outcome"] == "alert_sent"        # A подтверждён, B — первый такт
    text = calls["messages"][0]
    assert "antigravity:unavailable" in text
    assert "claude" not in text
    assert state(calls)["alerted"] == ["antigravity:unavailable"]
    set_snapshot(monkeypatch, A)
    assert tick(calls)["outcome"] == "deduped"
    assert len(calls["messages"]) == 1
    # B не был отмечен отправленным — его собственное подтверждение позже всё равно тревожит
    set_snapshot(monkeypatch, B)
    assert tick(calls)["outcome"] == "streak"
    assert tick(calls)["outcome"] == "alert_sent"
    assert "claude:unavailable" in calls["messages"][1]


def test_recovery_delivery_retry_alert_message_threshold_only(calls, monkeypatch):
    # повтор тревоги после отказа доставки тоже не тащит 1-тактовый симптом в текст
    set_snapshot(monkeypatch, A)
    tick(calls)                                          # streak по A
    calls["result"] = False
    assert tick(calls)["outcome"] == "delivery_failed"   # тревога по A не доставлена
    set_snapshot(monkeypatch, AB)                        # появился миг B
    calls["result"] = True
    result = tick(calls)
    assert result["outcome"] == "alert_sent"             # повтор тревоги — только по A
    assert "antigravity:unavailable" in calls["messages"][-1]
    assert "claude" not in calls["messages"][-1]
    assert state(calls)["alerted"] == ["antigravity:unavailable"]


# --- круг 2, п.6-7: сырой вывод, замок, FIFO ------------------------------------------------------


def test_delivery_does_not_leak_raw_orca_output(monkeypatch, capfd):
    # сток наследует stdout/stderr: сырой вывод orca не должен попадать в журнал юнита
    def noisy_sink(registry, sink_cmd, message, timeout_s=0, deadline=None):
        subprocess.run(["sh", "-c", "echo raw-orca-stdout; echo raw-orca-stderr 1>&2"],
                       check=False)
        return True

    monkeypatch.setattr(hw_duties, "deliver_sink", noisy_sink)
    assert wd.deliver("тревога") is True
    captured = capfd.readouterr()
    assert "raw-orca-stdout" not in captured.out
    assert "raw-orca-stderr" not in captured.err


def test_state_lock_wait_is_bounded(calls, monkeypatch):
    # чужой держатель замка состояния: ожидание NB-повторами до срока программы, не вечное
    set_snapshot(monkeypatch, A)
    directory = calls["state_dir"] / "hw-run" / "quota-watchdog"
    directory.mkdir(parents=True)
    holder = os.open(directory / "state.json.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        monkeypatch.setattr(wd, "DELIVERY_BUDGET_S", 0.2)
        with pytest.raises(RuntimeError):
            tick(calls)
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)


class FakeTime:
    """Детерминированные часы: sleep продвигает время, реальные паузы исключены."""

    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def test_state_lock_wait_does_not_overshoot_deadline(calls, monkeypatch):
    # круг 3 (п.4, ревью job-20261229T182739-28a846): сон в NB-повторах не длиннее
    # остатка срока, после сна срок сверяется заново — отказ не позже deadline
    # (старый код спал полные 50 мс поверх срока: 0.15 > 0.12)
    fake = FakeTime()
    monkeypatch.setattr(wd, "time", fake)
    directory = calls["state_dir"] / "hw-run" / "quota-watchdog"
    directory.mkdir(parents=True)
    lock = directory / "state.json.lock"
    holder = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    subject = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        deadline = fake.now + 0.12
        with pytest.raises(RuntimeError, match="замок состояния"):
            wd._acquire_lock(subject, deadline)
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)
        os.close(subject)
    assert fake.now <= deadline              # рубеж срока не перейдён
    assert all(s <= 0.05 for s in fake.slept)  # сон укорочен до остатка


def test_state_lock_expired_fails_without_sleep(calls, monkeypatch):
    # круг 3 (п.4): срок уже истёк — отказ сразу, без сна и без повтора
    fake = FakeTime()
    monkeypatch.setattr(wd, "time", fake)
    directory = calls["state_dir"] / "hw-run" / "quota-watchdog"
    directory.mkdir(parents=True)
    lock = directory / "state.json.lock"
    holder = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    subject = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        with pytest.raises(RuntimeError, match="замок состояния"):
            wd._acquire_lock(subject, fake.now - 1.0)
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)
        os.close(subject)
    assert fake.slept == []                 # спать не пришлось
    assert fake.now == 1000.0


def test_fifo_at_state_path_rejected_without_blocking(calls, monkeypatch):
    # посторонний FIFO в месте состояния: открытие не блокирует, не обычный файл —
    # читается как отсутствующий, на месте FIFO появляется свой обычный файл
    directory = calls["state_dir"] / "hw-run" / "quota-watchdog"
    directory.mkdir(parents=True)
    os.mkfifo(directory / "state.json")
    set_snapshot(monkeypatch, A)
    box = {}

    def run_tick():
        box["result"] = tick(calls)

    worker = threading.Thread(target=run_tick, daemon=True)
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), "такт заблокировался на FIFO в месте состояния"
    assert box["result"]["outcome"] == "streak"
    path = state_path_of(calls)
    assert not path.is_fifo()
    assert state(calls)["streaks"] == {"antigravity:unavailable": 1}


# --- круг 2, п.8: единые часы свежести — read_at снимка ------------------------------------------


def test_staleness_clocked_by_snapshot_read_at(monkeypatch):
    # снимок нормализован позже старта такта: свежость считается часами снимка
    # (read_at), а не отдельными часами такта — снятие и разбор на одних часах
    def iso(ts):
        return datetime.fromtimestamp(ts, PARIS).isoformat()

    data = {"available": True, "read_at": iso(DAY + 600), "accounts": [
        {"provider": p, "active": True, "status": None,
         "windows": [{"window": "session"}], "updated_at": iso(DAY - 600)}
        for p in wd.TRACKED]}
    set_snapshot(monkeypatch, data)
    monkeypatch.setattr(wd, "probe_keyring", lambda: "unlocked")
    # от read_at строкам 20 минут (> limits.MAX_AGE) — устарели, хотя от старта
    # такта им только 10 минут: часами такта они были бы «свежи»
    assert wd.provider_issues(data, DAY) == []
    assert wd.collect_issues(DAY) == sorted(f"{p}:stale" for p in wd.TRACKED)


# --- базовое поведение ----------------------------------------------------------------------------


def test_healthy_no_alert(calls):
    result = tick(calls)
    assert result["issues"] == [] and result["outcome"] == "ok"
    assert calls["messages"] == []
    assert state(calls) == fresh_state()


def test_transient_failure_no_alert(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    result = tick(calls)
    assert result["outcome"] == "streak"
    assert state(calls)["streaks"] == {"antigravity:unavailable": 1}
    assert calls["messages"] == []


def test_second_failure_alerts_then_dedupes(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    assert tick(calls)["outcome"] == "streak"
    assert tick(calls)["outcome"] == "alert_sent"
    assert len(calls["messages"]) == 1
    assert "antigravity:unavailable" in calls["messages"][0]
    # третий такт того же инцидента — без повторной тревоги
    assert tick(calls)["outcome"] == "deduped"
    assert len(calls["messages"]) == 1
    assert state(calls)["alerted"] == ["antigravity:unavailable"]


def test_keyring_locked_reported(calls, monkeypatch):
    monkeypatch.setattr(wd, "probe_keyring", lambda: "locked")
    set_snapshot(monkeypatch, A)
    tick(calls)
    result = tick(calls)
    assert result["outcome"] == "alert_sent"
    text = calls["messages"][-1]
    assert "keyring заперт" in text and "antigravity:unavailable" in text


def test_keyring_probe_failed_reported(calls, monkeypatch):
    monkeypatch.setattr(wd, "probe_keyring", lambda: "probe_failed")
    assert tick(calls)["issues"] == ["keyring_probe_failed"]


def test_stale_provider_alerts_after_two_ticks(calls, monkeypatch):
    set_snapshot(monkeypatch, snapshot_of(wd.TRACKED, updated=STALE))
    assert tick(calls)["issues"] == sorted(f"{p}:stale" for p in wd.TRACKED)
    assert calls["messages"] == []
    assert tick(calls)["outcome"] == "alert_sent"
    assert "claude:stale" in calls["messages"][0]


def test_orca_unavailable(calls, monkeypatch):
    set_snapshot(monkeypatch, {"available": False, "accounts": []})
    assert tick(calls)["issues"] == ["orca_unavailable"]


def test_night_defers_then_morning_flushes(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    tick(calls, now=NIGHT)
    assert tick(calls, now=NIGHT)["outcome"] == "deferred"
    assert calls["messages"] == []
    assert state(calls)["pending"] == ["antigravity:unavailable"]
    # третий ночной такт того же сбоя — уже отложено, без повтора записи
    assert tick(calls, now=NIGHT)["outcome"] == "held"
    # первый такт после 07:00 при живом сбое — отложенное доставлено
    result = tick(calls, now=MORNING)
    assert result["outcome"] == "alert_sent"
    assert len(calls["messages"]) == 1
    assert state(calls)["pending"] == [] and state(calls)["alerted"] == ["antigravity:unavailable"]


def test_night_recovery_drops_pending(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    tick(calls, now=NIGHT)
    tick(calls, now=NIGHT)
    assert state(calls)["pending"] == ["antigravity:unavailable"]
    # за ночь починилось (тревога не уходила): утром отложенное выбрасывается без доставки
    set_snapshot(monkeypatch, HEALTHY)
    result = tick(calls, now=MORNING)
    assert result["outcome"] == "ok"
    assert calls["messages"] == []
    assert state(calls) == fresh_state()


def test_recovery_notice_and_rearm(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    tick(calls)
    tick(calls)
    assert len(calls["messages"]) == 1
    set_snapshot(monkeypatch, HEALTHY)
    result = tick(calls)
    assert result["outcome"] == "recovery_sent"
    assert len(calls["messages"]) == 2 and "восстановились" in calls["messages"][1]
    assert state(calls) == fresh_state()
    # повторный инцидент снова тревожит (повестка очищена)
    set_snapshot(monkeypatch, A)
    tick(calls)
    assert tick(calls)["outcome"] == "alert_sent"
    assert len(calls["messages"]) == 3


def test_dry_run_touches_nothing(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    result = tick(calls, dry_run=True)
    assert result["issues"] == ["antigravity:unavailable"]
    assert result["message"] and "antigravity" in result["message"]
    assert not calls["state_dir"].exists()
    assert calls["messages"] == []


# --- п.4: состояние восстановления и тишина -------------------------------------------------------


def test_recovery_persisted_even_when_delivery_fails(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    tick(calls)
    tick(calls)                                   # тревога ушла
    alerted = len(calls["messages"])
    set_snapshot(monkeypatch, HEALTHY)
    calls["result"] = False                       # сток отказал на уведомлении
    result = tick(calls)
    assert result["outcome"] == "recovery_failed"
    assert len(calls["messages"]) == alerted      # уведомление не доставлено
    # здоровый переход зафиксирован независимо от доставки: ничего активного не осталось
    assert state(calls) == {**fresh_state(), "pending_recovery": True}
    # новый сбой не подавлен: активного инцидента больше нет
    set_snapshot(monkeypatch, A)
    calls["result"] = True
    tick(calls)
    assert tick(calls)["outcome"] == "alert_sent"
    assert len(calls["messages"]) == alerted + 1


def test_recovery_deferred_at_night_flushed_at_morning(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    tick(calls)
    tick(calls)                                   # тревога днём
    alerted = len(calls["messages"])
    set_snapshot(monkeypatch, HEALTHY)
    result = tick(calls, now=NIGHT)
    assert result["outcome"] == "recovery_deferred"
    assert len(calls["messages"]) == alerted      # ночью не доставляется
    assert state(calls)["pending_recovery"] is True
    result = tick(calls, now=MORNING)
    assert result["outcome"] == "recovery_sent"
    assert "восстановились" in calls["messages"][-1]
    assert state(calls)["pending_recovery"] is False


def test_failed_recovery_notice_retried(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    tick(calls)
    tick(calls)
    set_snapshot(monkeypatch, HEALTHY)
    calls["result"] = False
    assert tick(calls)["outcome"] == "recovery_failed"
    assert state(calls)["pending_recovery"] is True
    calls["result"] = True
    assert tick(calls)["outcome"] == "recovery_sent"
    assert len(calls["messages"]) == 2
    assert state(calls)["pending_recovery"] is False


# --- п.5: гистерезис и дедупликация по каждому симптому -------------------------------------------


def test_symptom_switch_resets_streak_no_alert(calls, monkeypatch):
    # A -> B: у каждого симптома первый такт, тревоги нет
    set_snapshot(monkeypatch, A)
    assert tick(calls)["outcome"] == "streak"
    set_snapshot(monkeypatch, B)
    result = tick(calls)
    assert result["outcome"] == "streak"
    assert state(calls)["streaks"] == {"claude:unavailable": 1}
    assert calls["messages"] == []


def test_alternating_symptoms_alert_once(calls, monkeypatch):
    # A -> A -> A+B -> A -> A+B: тревога один раз по A, B ни разу не подтверждён
    set_snapshot(monkeypatch, A)
    assert tick(calls)["outcome"] == "streak"
    assert tick(calls)["outcome"] == "alert_sent"          # A подтверждён
    set_snapshot(monkeypatch, AB)
    assert tick(calls)["outcome"] == "deduped"             # A+B: B первый такт
    set_snapshot(monkeypatch, A)
    assert tick(calls)["outcome"] == "deduped"             # A: B ушёл
    set_snapshot(monkeypatch, AB)
    assert tick(calls)["outcome"] == "deduped"             # A+B: B снова первый такт
    assert len(calls["messages"]) == 1


def test_persistent_new_symptom_alerts_once(calls, monkeypatch):
    # A -> A -> A+B -> A+B: второй симптом подтверждён — одна тревога по B, без повторов
    set_snapshot(monkeypatch, A)
    tick(calls)
    assert tick(calls)["outcome"] == "alert_sent"
    set_snapshot(monkeypatch, AB)
    assert tick(calls)["outcome"] == "deduped"             # A+B: B первый такт
    assert tick(calls)["outcome"] == "alert_sent"          # A+B: B подтверждён
    text = calls["messages"][-1]
    assert "claude:unavailable" in text and "antigravity:unavailable" in text
    assert tick(calls)["outcome"] == "deduped"
    assert len(calls["messages"]) == 2
    assert state(calls)["alerted"] == ["antigravity:unavailable", "claude:unavailable"]


# --- п.6: отказ доставки не молчит -----------------------------------------------------------------


def test_failed_delivery_not_marked_sent(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    tick(calls)                                  # streak = 1
    calls["result"] = False                      # сток отказал
    assert tick(calls)["outcome"] == "delivery_failed"
    assert state(calls)["alerted"] == []         # не отмечено отправленным
    calls["result"] = True
    assert tick(calls)["outcome"] == "alert_sent"  # повтор на следующем такте


def test_unreadable_sink_reported_not_raised(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    tick(calls)

    def unreadable(text, sink=None, deadline=None):
        raise hw_duties.SinkUnreadable("orca worktree show вернул код 1")

    monkeypatch.setattr(wd, "deliver", unreadable)
    result = tick(calls)
    assert result["outcome"] == "delivery_failed"
    assert result["delivery_error"] == "orca worktree show вернул код 1"
    assert state(calls)["alerted"] == []         # тревога не названа отправленной


def test_main_exit_nonzero_when_delivery_fails(calls, monkeypatch, capsys):
    monkeypatch.setattr(wd, "tick", partial(wd.tick, now=DAY))
    set_snapshot(monkeypatch, A)
    assert wd.main(["--state-dir", str(calls["state_dir"])]) == 0     # первый такт: streak
    calls["result"] = False
    code = wd.main(["--state-dir", str(calls["state_dir"])])
    out = capsys.readouterr().out
    assert code == 1
    assert "всё в норме" not in out and "не доставлена" in out


def test_main_exit_nonzero_when_recovery_notice_fails(calls, monkeypatch, capsys):
    monkeypatch.setattr(wd, "tick", partial(wd.tick, now=DAY))
    set_snapshot(monkeypatch, A)
    wd.main(["--state-dir", str(calls["state_dir"])])
    wd.main(["--state-dir", str(calls["state_dir"])])                 # тревога ушла
    set_snapshot(monkeypatch, HEALTHY)
    calls["result"] = False
    code = wd.main(["--state-dir", str(calls["state_dir"])])
    out = capsys.readouterr().out
    assert code == 1
    assert "всё в норме" not in out and "не доставлена" in out


def test_deliver_passes_deadline_to_sink(monkeypatch):
    seen = {}

    def fake_sink(registry, sink_cmd, message, timeout_s=0, deadline=None):
        seen.update(registry=registry, cmd=sink_cmd, text=message, deadline=deadline)
        return True

    monkeypatch.setattr(hw_duties, "deliver_sink", fake_sink)
    before = time.monotonic()
    assert wd.deliver("тревога") is True
    after = time.monotonic()
    assert seen["cmd"] is None and seen["text"] == "тревога"
    assert seen["registry"] == {"sink": {"worktree": wd.DEFAULT_SINK}}
    # срок программы монотонный, с бюджетом такта: раньше deadline не бывает
    assert before + wd.DELIVERY_BUDGET_S <= seen["deadline"] <= after + wd.DELIVERY_BUDGET_S


# --- п.7: укрепление состояния и замка -------------------------------------------------------------


def test_state_dir_symlink_refused(calls, monkeypatch):
    directory = calls["state_dir"] / "hw-run" / "quota-watchdog"
    directory.parent.mkdir(parents=True)
    outside = calls["state_dir"] / "outside"
    outside.mkdir()
    directory.symlink_to(outside)
    set_snapshot(monkeypatch, A)
    with pytest.raises(RuntimeError):
        tick(calls)


def test_lock_symlink_refused(calls, monkeypatch):
    directory = calls["state_dir"] / "hw-run" / "quota-watchdog"
    directory.mkdir(parents=True)
    outside = calls["state_dir"] / "outside.lock"
    outside.write_text("x", encoding="utf-8")
    (directory / "state.json.lock").symlink_to(outside)
    set_snapshot(monkeypatch, A)
    with pytest.raises(OSError):
        tick(calls)


def test_state_file_symlink_not_followed(calls, monkeypatch):
    set_snapshot(monkeypatch, A)
    tick(calls)
    path = state_path_of(calls)
    outside = calls["state_dir"] / "victim.json"
    content = json.dumps({**fresh_state(), "streaks": {"claude:stale": 5},
                          "alerted": ["claude:stale"]})
    outside.write_text(content, encoding="utf-8")
    path.unlink()
    path.symlink_to(outside)                     # подмена состояния симлинком
    set_snapshot(monkeypatch, HEALTHY)
    result = tick(calls)
    assert result["outcome"] == "ok"             # подменённое не прочитано: активных нет
    assert not path.is_symlink()                 # на месте симлинка — свой обычный файл
    assert state(calls) == fresh_state()
    assert outside.read_text(encoding="utf-8") == content   # жертва не тронута


def test_state_schema_invalid_entries_dropped(calls):
    directory = calls["state_dir"] / "hw-run" / "quota-watchdog"
    directory.mkdir(parents=True)
    path = directory / "state.json"
    path.write_text(json.dumps({
        "streaks": {"claude:stale": 3, "evil:symptom": 9, "ok": "x", "keyring_locked": True},
        "alerted": ["keyring_locked", "постороннее слово", 5, "claude:nonsense"],
        "pending": "не список",
        "pending_recovery": "да",
        "incident_alerted": "почти",
        "unknown": 1,
    }), encoding="utf-8")
    assert wd._read_state(path) == {"streaks": {"claude:stale": 3},
                                    "alerted": ["keyring_locked"],
                                    "pending": [], "pending_recovery": False,
                                    "incident_alerted": False}


def test_state_file_of_other_owner_ignored(calls, monkeypatch):
    directory = calls["state_dir"] / "hw-run" / "quota-watchdog"
    directory.mkdir(parents=True)
    path = directory / "state.json"
    path.write_text(json.dumps({**fresh_state(), "streaks": {"claude:stale": 9}}),
                    encoding="utf-8")
    real = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real + 1000)
    assert wd._read_state(path) == fresh_state()


def test_state_dir_and_lock_modes(calls):
    tick(calls)
    directory = calls["state_dir"] / "hw-run" / "quota-watchdog"
    lock = directory / "state.json.lock"
    assert (directory.stat().st_mode & 0o777) == 0o700
    assert (lock.stat().st_mode & 0o777) == 0o600
    assert not lock.is_symlink()
    directory.chmod(0o755)
    tick(calls)
    assert (directory.stat().st_mode & 0o777) == 0o700     # приведён обратно


# --- п.8: контракт свежести против настоящего limits.normalize -------------------------------------


def raw_orca_payload(ages):
    """Реалистичный ответ `orca account list --json`: возраст updatedAt в секундах до DAY."""
    rates = {}
    for provider, age in ages.items():
        rates[provider] = {
            "status": "ok", "updatedAt": (DAY - age) * 1000,
            "session": {"usedPercent": 40, "resetsAt": (DAY + 3600) * 1000,
                        "windowMinutes": 180},
        }
    return {"ok": True, "result": {"rateLimits": rates}}


def test_freshness_contract_matches_limits_normalize():
    raw = raw_orca_payload({"claude": 60, "codex": 16 * 60, "cursor": 21 * 60,
                             "antigravity": 60})
    data = limits.normalize(raw, now=DAY)       # настоящий normalize, фиксированное время
    rows = {r["provider"]: r for r in data["accounts"]}
    assert rows["claude"]["windows"]                       # свежая строка несёт окна
    # строки старше limits.MAX_AGE теряют окна, но сохраняют updated_at
    for provider in ("codex", "cursor"):
        assert not rows[provider]["windows"] and rows[provider]["updated_at"]
    # 16- и 21-минутные строки — устаревшие, а не «выпавшие»
    assert wd.provider_issues(data, DAY) == ["codex:stale", "cursor:stale"]
