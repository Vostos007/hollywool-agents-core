"""Сторож индикаторов Orca и системного keyring (лимиты не должны выпадать молча).

Один такт: снимок `limits.snapshot(cache=False)` (провайдеры claude, codex, cursor,
antigravity) и состояние запертости keyring через busctl. Гистерезис — по каждому
симптому отдельно: право на тревогу после FAIL_THRESHOLD тактов подряд, повторная
тревога — только для нового симптома, снятие с повестки — только с уходом симптома.
Тревога уходит в карточку стока (тот же приём, что у сторожа дел hw_duties), ночь
22:00–07:00 Europe/Paris — только в отложенные. Выздоровление фиксируется в состоянии
всегда, уведомление о нём живёт в своей очереди (pending_recovery) и ждёт утра или
своей доставки. Хранятся только статусные слова и метки времени: ни имейлов, ни
токенов, ни ярлыков Orca, ни значений окон.

Состояние: $XDG_STATE_HOME/hw-run/quota-watchdog/state.json (0600) под flock.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_duties  # noqa: E402
import limits  # noqa: E402

TRACKED = ("claude", "codex", "cursor", "antigravity")
# Свежесть — контракт limits: старше MAX_AGE строки уже без окон, но с меткой
# updated_at — это «устарел», а не «выпал» (ревью job-20261229T154504, п.8).
STALE_SECONDS = limits.MAX_AGE
FAIL_THRESHOLD = 2            # подряд идущих такта с симптомом до права на тревогу
KEYRING_TIMEOUT_S = 5.0
DELIVERY_BUDGET_S = 55.0      # замок состояния+стока и доставка внутри TimeoutStartSec=90; пробы — до этого срока
STATE_REL = Path("hw-run") / "quota-watchdog"
DEFAULT_SINK = "path:~/Dev/hollywool-agents"   # тот же сток, что в config/regular-duties.yaml
BUILTIN_ISSUES = ("keyring_locked", "keyring_probe_failed", "orca_unavailable")
MAX_STATE_BYTES = 64 * 1024
DELIVERY_FAILURES = ("delivery_failed", "recovery_failed")


def state_path(state_dir=None) -> Path:
    base = Path(state_dir) if state_dir else Path(
        os.environ.get("XDG_STATE_HOME") or Path(os.path.expanduser("~")) / ".local" / "state")
    return base / STATE_REL / "state.json"


def probe_keyring() -> str:
    """locked | unlocked | probe_failed. Только логическое состояние, никаких секретов."""
    try:
        proc = subprocess.run(
            ["busctl", "--user", "get-property", "org.freedesktop.secrets",
             "/org/freedesktop/secrets/collection/login",
             "org.freedesktop.Secret.Collection", "Locked"],
            capture_output=True, timeout=KEYRING_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return "probe_failed"
    if proc.returncode != 0:
        return "probe_failed"
    text = proc.stdout.decode("utf-8", "replace").strip()
    if text == "b true":
        return "locked"
    if text == "b false":
        return "unlocked"
    return "probe_failed"


def _row_is_stale(row: dict, now: float) -> bool:
    """Свежесть строки по updated_at. Метки нет или не разбирается — устарела (консервативно)."""
    updated = row.get("updated_at")
    if not isinstance(updated, str):
        return True
    try:
        return now - dt.datetime.fromisoformat(updated).timestamp() > STALE_SECONDS
    except ValueError:
        return True


def provider_issues(data, now: float) -> list[str]:
    """Недостатки снимка по отслеживаемым провайдерам, только статусные ключи.

    Свежесть проверяется раньше окон: limits снимает окна со строк старше MAX_AGE,
    но оставляет updated_at — такая строка «устарела», а не «выпала»."""
    if not isinstance(data, dict) or data.get("available") is not True:
        return ["orca_unavailable"]
    rows = data.get("accounts")
    rows = rows if isinstance(rows, list) else []
    out = []
    for provider in TRACKED:
        mine = [r for r in rows if isinstance(r, dict)
                and r.get("provider") == provider and r.get("active") is True]
        row = mine[0] if mine else None
        if row is not None and _row_is_stale(row, now):
            out.append(f"{provider}:stale")
        elif row is None or row.get("status") == "unavailable" or not row.get("windows"):
            out.append(f"{provider}:unavailable")
    return out


def _snapshot_clock(data, fallback: float) -> float:
    """Часы классификации свежести — read_at нормализации снимка, не отдельные
    часы такта: снятие и разбор согласованы по MAX_AGE одними часами (п.8).
    Нет или не разбирается — так и быть, часы такта (консервативный запас)."""
    read_at = data.get("read_at") if isinstance(data, dict) else None
    if isinstance(read_at, str):
        try:
            return dt.datetime.fromisoformat(read_at).timestamp()
        except ValueError:
            pass
    return fallback


def collect_issues(now: float) -> list[str]:
    data = limits.snapshot(cache=False)
    issues = provider_issues(data, _snapshot_clock(data, now))
    state = probe_keyring()
    if state == "locked":
        issues.append("keyring_locked")
    elif state == "probe_failed":
        issues.append("keyring_probe_failed")
    return sorted(set(issues))


def message(issues: list[str]) -> str:
    parts = []
    if "keyring_locked" in issues:
        parts.append("keyring заперт")
    if "keyring_probe_failed" in issues:
        parts.append("keyring: состояние не читается")
    if "orca_unavailable" in issues:
        parts.append("снимок Orca недоступен")
    providers = [i for i in issues if i not in BUILTIN_ISSUES]
    if providers:
        parts.append("индикаторы выпали: " + ", ".join(providers))
    return "hw-run quota watchdog: " + "; ".join(parts)


RECOVERY = "hw-run quota watchdog: показатели восстановились, keyring и квоты Orca читаются"


@contextlib.contextmanager
def _muted_fds():
    """Сырой вывод стока (orca наследует stdout/stderr) — в /dev/null: в журнал
    юнита попадают только наши собственные строки, не чужой вывод (п.6)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    with open(os.devnull, "wb") as null:
        saved = (os.dup(1), os.dup(2))
        try:
            os.dup2(null.fileno(), 1)
            os.dup2(null.fileno(), 2)
            yield
        finally:
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            os.close(saved[0])
            os.close(saved[1])


def deliver(message_text: str, sink: str | None = None,
            deadline: float | None = None) -> bool:
    """Доставка в сток; False и SinkUnreadable — не доставлено.

    Один срок программы (монотонный) ограничивает замок стока и вызовы orca так,
    чтобы такт уложился в TimeoutStartSec=90 юнита с запасом на запись состояния.
    Вызовы orca идут под /dev/null на stdout/stderr: сырой вывод в журнал не идёт."""
    registry = {"sink": {"worktree": sink or DEFAULT_SINK}}
    if deadline is None:
        deadline = time.monotonic() + DELIVERY_BUDGET_S
    with _muted_fds():
        return hw_duties.deliver_sink(registry, None, message_text, deadline=deadline)


# --- состояние -----------------------------------------------------------------------------------


def _fresh_state() -> dict:
    # incident_alerted — была ли доставлена тревога в текущем эпизоде сбоя
    # (независимо от того, какой именно симптом сейчас жив) (п.4).
    return {"streaks": {}, "alerted": [], "pending": [], "pending_recovery": False,
            "incident_alerted": False}


def _valid_symptom(name) -> bool:
    """Только слово из собственного словаря сторожа; постороннее в состояние не пишется."""
    if not isinstance(name, str) or not name or len(name) > 64:
        return False
    if name in BUILTIN_ISSUES:
        return True
    provider, _, kind = name.partition(":")
    return provider in TRACKED and kind in ("stale", "unavailable")


def _clean_list(items) -> list[str]:
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if _valid_symptom(item) and item not in out:
            out.append(item)
    return out


def _sanitize_state(data) -> dict:
    """Строгая схема: неизвестные ключи и битые записи отбрасываются по одной."""
    out = _fresh_state()
    if not isinstance(data, dict):
        return out
    streaks = data.get("streaks")
    if isinstance(streaks, dict):
        for key, value in streaks.items():
            if _valid_symptom(key) and type(value) is int and 0 <= value < 10**6:
                out["streaks"][key] = value
    for field in ("alerted", "pending"):
        out[field] = _clean_list(data.get(field))
    if type(data.get("pending_recovery")) is bool:
        out["pending_recovery"] = data["pending_recovery"]
    if type(data.get("incident_alerted")) is bool:
        out["incident_alerted"] = data["incident_alerted"]
    return out


def _read_state(path: Path) -> dict:
    """Чтение без следования симлинкам и без блокировки: посторонний FIFO в месте
    состояния не подвешивает такт; чужой или не обычный файл — как отсутствующий."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return _fresh_state()
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() \
                or info.st_size > MAX_STATE_BYTES:
            return _fresh_state()
        try:
            data = json.load(f)
        except ValueError:
            return _fresh_state()
    return _sanitize_state(data)


def _write_state(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = None
    try:
        fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=".state-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.chmod(name, 0o600)
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        name = None
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def _ensure_state_dir(directory: Path) -> None:
    """Каталог состояния — свой обычный каталог 0700; подменённый или чужой — отказ."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError(f"каталог состояния {directory}: не свой обычный каталог")
    os.chmod(directory, 0o700)


# --- такт ----------------------------------------------------------------------------------------


def _acquire_lock(fd: int, deadline: float) -> None:
    """Замок состояния: NB-повторы до общего срока программы — вечного ожидания
    чужого держателя замка нет (п.6). Сон не длиннее остатка срока, после сна
    срок сверяется заново: ожидание не переходит рубеж дедлайна
    (ревью job-20261229T182739-28a846, п.4)."""
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise RuntimeError("замок состояния не взят до срока программы")
            time.sleep(min(0.05, rem))
            if time.monotonic() >= deadline:
                raise RuntimeError("замок состояния не взят до срока программы")


def tick(*, now=None, sink=None, state_dir=None, dry_run=False) -> dict:
    """Один такт сторожа. Возвращает машинный итог; сухой прогон только смотрит."""
    now = time.time() if now is None else now
    issues = collect_issues(now)
    if dry_run:
        return {"issues": issues, "night": hw_duties.in_night_window(now),
                "message": message(issues) if issues else None}

    path = state_path(state_dir)
    _ensure_state_dir(path.parent)
    # O_NONBLOCK: посторонний FIFO на месте state.json.lock не подвешивает
    # открытие (круг 4, ревью job-20261229T190024-40428f, п.2)
    lock_fd = os.open(str(path) + ".lock",
                      os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
                      | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(lock_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"замок состояния {path}.lock: не свой обычный файл")
        os.fchmod(lock_fd, 0o600)
        # Один срок программы на замок состояния и доставку: ожидание замка не
        # может съесть такт целиком — остаток всегда остаётся доставке (п.6).
        deadline = time.monotonic() + DELIVERY_BUDGET_S
        _acquire_lock(lock_fd, deadline)
        state = _read_state(path)
        result = _decide(state, issues, now, sink, deadline,
                         persist=lambda: _write_state(path, state))
        _write_state(path, state)
        return {"issues": issues, "night": hw_duties.in_night_window(now), **result}
    finally:
        # close снимает и взятый flock; отдельный LOCK_UN не нужен: он выполнялся
        # даже когда fstat забраковал fd (круг 4, ревью job-20261229T190024-40428f, п.2)
        os.close(lock_fd)


def _short(text: str) -> str:
    return " ".join(str(text).split())[:200]


def _try_deliver(text: str, sink, deadline: float) -> tuple[bool, dict]:
    """Доставка с перехватом отказа стока: (доставлено?, краткая причина без сырого вывода).

    False и SinkUnreadable — не доставлено; сообщение исключения — наше короткое
    слово о стоке, без сырого stdout/stderr Orca."""
    try:
        return deliver(text, sink, deadline=deadline), {}
    except hw_duties.SinkUnreadable as exc:
        return False, {"delivery_error": _short(str(exc))}


def _decide(state: dict, issues: list[str], now: float, sink,
            deadline: float, persist=None) -> dict:
    """Логика одного такта над изменяемым state (streaks/alerted/pending/...).

    incident_alerted — память «тревога уже доставлялась» по эпизоду сбоя в целом,
    а не по набору симптомов: смена симптома не гасит обязанность уведомить о
    выздоровлении (п.4). Тревога строится и отмечается только по подтверждённым
    порогом симптомам: разовый миг не попадает ни в текст, ни в alerted (п.5).
    pending_recovery гасится только доставкой уведомления или новой доставленной
    тревогой, разовый миг его не трогает (п.4)."""
    night = hw_duties.in_night_window(now)
    had_alerted = bool(state["alerted"])   # снято ДО чистки: полный выздоровление ещё помнит тревогу
    # Гистерезис по каждому симптому: считаются подряд идущие такты, ушедший сбрасывается.
    for symptom in issues:
        state["streaks"][symptom] = state["streaks"].get(symptom, 0) + 1
    for symptom in [s for s in state["streaks"] if s not in issues]:
        del state["streaks"][symptom]
    for symptom in [s for s in state["alerted"] if s not in issues]:
        state["alerted"].remove(symptom)     # снятие с повестки — только уход симптома
    state["pending"] = [s for s in state["pending"] if s in issues]

    if not issues:
        # Выздоровление фиксируется всегда, доставка уведомления — отдельная очередь.
        state["alerted"] = []
        state["streaks"] = {}
        state["pending"] = []
        if not (had_alerted or state["incident_alerted"] or state["pending_recovery"]):
            return {"outcome": "ok"}
        if night:
            state["pending_recovery"] = True
            state["incident_alerted"] = False
            return {"outcome": "recovery_deferred"}
        # Переход к здоровью и постановка в очередь — ДО попытки доставки: крах
        # доставки не теряет сам факт выздоровления (п.4).
        state["pending_recovery"] = True
        state["incident_alerted"] = False
        if persist is not None:
            persist()
        ok, err = _try_deliver(RECOVERY, sink, deadline)
        state["pending_recovery"] = not ok
        return {"outcome": "recovery_sent" if ok else "recovery_failed", **err}

    qualified = [s for s in issues if state["streaks"][s] >= FAIL_THRESHOLD]
    fresh = [s for s in qualified if s not in state["alerted"]]
    if not fresh:
        if state["alerted"]:
            return {"outcome": "deduped"}    # инцидент продолжается — тревога уже ушла
        return {"outcome": "streak"}         # разовый миг — молчим
    if night:
        if all(s in state["pending"] for s in fresh):
            return {"outcome": "held"}
        state["pending"] = sorted(set(state["pending"]) | set(fresh))
        return {"outcome": "deferred"}
    state["pending"] = []
    text = message(qualified)
    ok, err = _try_deliver(text, sink, deadline)
    if ok:
        state["alerted"] = list(qualified)      # доложено только подтверждённое порогом
        state["incident_alerted"] = True
        state["pending_recovery"] = False       # новая доставленная тревога поглощает старое выздоровление
        return {"outcome": "alert_sent", "message": text}
    return {"outcome": "delivery_failed", **err}   # alerted не растёт: повтор на следующем такте


def _human_line(result: dict) -> str:
    """Одна строка для журнала: «всё в норме» — только для исхода ok."""
    if result.get("message"):
        return result["message"]
    outcome = result.get("outcome")
    issues = result.get("issues") or []
    if outcome == "ok":
        return "hw-run quota watchdog: всё в норме"
    if outcome == "recovery_sent":
        return RECOVERY
    if outcome == "recovery_deferred":
        return "hw-run quota watchdog: выздоровление ночью — уведомление отложено к утру"
    if outcome in DELIVERY_FAILURES:
        what = "тревога" if outcome == "delivery_failed" else "уведомление о восстановлении"
        reason = result.get("delivery_error") or "сток отказал"
        return f"hw-run quota watchdog: {what} не доставлена, повтор на следующем такте: {reason}"
    if outcome == "alert_sent":
        return message(issues)
    notes = {"streak": "не подтверждён двумя тактами", "deduped": "тревога уже уходила",
             "deferred": "ночь — отложено к утру", "held": "ночь — уже отложено"}
    return f"{message(issues)} ({notes.get(outcome, outcome)})"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Сторож лимитов Orca и keyring")
    parser.add_argument("--dry-run", action="store_true", help="только показать, ничего не менять")
    parser.add_argument("--json", action="store_true", help="машинный вывод такта")
    parser.add_argument("--sink-worktree", help="селектор стока (по умолчанию — как в реестре дел)")
    parser.add_argument("--state-dir", help="каталог состояния (по умолчанию XDG_STATE_HOME)")
    args = parser.parse_args(argv)
    try:
        result = tick(sink=args.sink_worktree, state_dir=args.state_dir, dry_run=args.dry_run)
    except (OSError, RuntimeError) as exc:
        print(f"hw-run quota watchdog: состояние не открыто: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False) if args.json else _human_line(result))
    return 1 if result.get("outcome") in DELIVERY_FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
