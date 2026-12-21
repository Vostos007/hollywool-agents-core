#!/usr/bin/env python3
"""failed_services — службы с постоянным таймером, которые не работают дольше суток.

Дело реестра config/regular-duties.yaml (findings: true): строка в stdout - находка,
её доставляет сторож `hw-run duties check`; пустой stdout - всё в порядке.
Замер 21.12.2026: 7 служб стояли в сбое неделями, и никто об этом не сообщал.

Смотрятся службы обоих менеджеров systemd (пользовательский и системный), которые
запускает непереходный таймер: разовые запуски (systemd-run) остаются в списке
failed навсегда и тревогой не являются. Начало серии сбоев берётся из журнала:
самая ранняя запись о сбое после последней записи «Finished». Служба, которая то падает,
то работает, в находку не попадает. Успех - только запись «Finished»: если она потеряна,
а до неё были сбои, находка останется (лишняя тревога лучше пропущенной поломки).
Таймер, который сам в failed, службу не запускает, и в её журнале пусто: он тоже находка.
Граница: таймер в состоянии inactive (выключен или не смог включиться) не замечается.

Проверяются разовые службы (Type=oneshot) без ExecCondition, ExecStop и ExecStopPost:
у них «Finished» пишется в самом конце удачной работы, после неё падать нечему.
LogLevelMax строже info тоже исключает проверку: успехи в журнал не попадают.
Остальные, если появятся, называются в находке как непроверяемые, а не считаются здоровыми.

Коды: 0 - проверка состоялась (есть находки или нет), 2 - systemd или журнал не
ответили; тогда состояние служб неизвестно, и сторож дел сообщит о сбое самой проверки.
Ничего не меняет: только чтение.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

DAY_S = 86400
HORIZON = "-30d"  # глубже журнал не читаем: серия длиннее месяца и так находка
TIMEOUT_S = 120
STATE_PROPS = "ActiveState,StateChangeTimestamp"
EXTRA_STEPS = ("ExecCondition", "ExecStop", "ExecStopPost")  # пустые systemctl show не печатает
SCOPES = ("--user", "--system")
# Постоянные идентификаторы сообщений systemd (journalctl --catalog).
UNIT_FAILED = "d9b373ed55a64feb8242e02dbe79a49c"  # «Failed with result»: упала сама служба
# «Failed to start», «Dependency failed», «Assertion failed»: задание запуска не выполнено.
# Служба при этом могла и не запускаться и остаться inactive.
START_FAILED = "be02cf6855d2428ba40df7e9d022f03d"
LOG_LEVELS_WITH_SUCCESS = ("-1", "6", "7")  # не задан, info, debug: «Finished» пишется с уровнем info
FAILURES = (UNIT_FAILED, START_FAILED)
UNIT_STARTED = "39f53479d3a045ac8e11786248231fbf"
# Под номером UNIT_STARTED systemd пишет и «X was skipped because of an unmet condition»
# (Condition*=, ExecCondition=): работа не выполнялась, это не успех и не сбой.
UNIT_SKIPPED = "skipped"
# Описание службы само может начинаться с «Finished», поэтому текст пропуска ищется отдельно.
SKIP_TEXTS = (" skipped, unmet condition check ",  # systemd 257 из Debian 13
              " skipped, no trigger condition checks were met",
              " was skipped because ")  # исходный текст systemd


class ProbeError(Exception):
    pass


def _run(argv: list[str]) -> str:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                              timeout=TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProbeError(f"{argv[0]}: {type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise ProbeError(f"{' '.join(argv[:3])}: код {proc.returncode}: {proc.stderr.strip()[:200]}")
    if proc.stderr.strip():  # например, часть файлов журнала не читается, а код 0
        raise ProbeError(f"{' '.join(argv[:3])}: предупреждение: {proc.stderr.strip()[:200]}")
    return proc.stdout


def _json(text: str, what: str):
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ProbeError(f"{what}: неразборчивый JSON") from exc


def _show(scope: str, props: str, units: list[str], run, optional: tuple = ()) -> list[dict]:
    """Свойства юнитов; optional - свойства, которых в ответе может не быть. Без имён `systemctl show` описал бы сам менеджер, поэтому пусто."""
    if not units:
        return []
    blocks = run(["systemctl", scope, "show", "--timestamp=unix", "-p", ",".join((props, *optional)), "--", *units]).strip().split("\n\n")
    rows = [dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            for block in blocks]
    if len(rows) != len(units) or any(set(row) - set(optional) != set(props.split(",")) for row in rows):
        raise ProbeError(f"systemctl {scope} show: ответ не на все юниты")
    return rows


def persistent_timers(scope: str, run=_run) -> list[dict]:
    """Непереходные таймеры, которые запускают службы, и состояние самих таймеров."""
    listed = _json(run(["systemctl", scope, "list-units", "--type=timer", "--all", "--output=json"]),
                   f"systemctl {scope} list-units")
    return [row for row in _show(scope, f"Id,Unit,Transient,{STATE_PROPS}", [item["unit"] for item in listed], run)
            if row["Transient"] == "no" and row["Unit"].endswith(".service")]


def _state_since(row: dict, *states: str) -> float | None:
    """С какого времени юнит в одном из состояний states; None - он в другом."""
    return float(row["StateChangeTimestamp"].removeprefix("@")) if row["ActiveState"] in states else None


def failing_since(events: list[tuple[float, str]]) -> float | None:
    """Время самого раннего сбоя после последнего успеха; None - сбоя после успеха нет.

    events - (время, вид) от новых к старым. Номер запуска не используется: сбой до
    выдачи номера (предел частых запусков, зависимость) несёт номер прошлого запуска.
    """
    since = None
    for moment, kind in events:
        if kind == UNIT_STARTED:
            break
        if kind in FAILURES:
            since = moment
    return since


def _events(scope: str, unit: str, run) -> list[tuple[float, str]]:
    out = run(["journalctl", scope, "-u", unit, "--since", HORIZON, "-r", "-o", "json",
               "--all",  # без него поле длиннее 4096 байт приходит как null
               "--output-fields=MESSAGE,MESSAGE_ID", "--no-pager",
               *(f"MESSAGE_ID={kind}" for kind in (*FAILURES, UNIT_STARTED))])
    events = []
    for line in out.splitlines():
        record = _json(line, f"journalctl {unit}")
        kind = record.get("MESSAGE_ID")
        if kind in (*FAILURES, UNIT_STARTED):
            if kind == UNIT_STARTED and (not record["MESSAGE"].startswith("Finished ")
                                         or any(text in record["MESSAGE"] for text in SKIP_TEXTS)):
                kind = UNIT_SKIPPED
            events.append((int(record["__REALTIME_TIMESTAMP"]) / 1e6, kind))
    return events


def service_since(scope: str, unit: str, run=_run) -> float | None:
    """Начало серии сбоев разовой (oneshot) службы; None - серии нет.

    Решает журнал: `systemctl reset-failed` делает упавшую службу inactive, но сбоя
    не отменяет. Состояние читается после журнала и нужно, только если сбоя после успеха
    в журнале нет: failed - запись потеряна, activating - запуск ещё идёт, а у oneshot по
    умолчанию нет предела времени, и зависший сбоя не запишет. Верим времени состояния: если
    служба упала или запустилась между чтениями, оно свежее, и находки не будет.
    Потерю записей в середине серии заметить нечем.
    """
    since = failing_since(_events(scope, unit, run))
    if since is not None:
        return since
    return _state_since(_show(scope, STATE_PROPS, [unit], run)[0], "failed", "activating")


def survey(now: float, run=_run) -> tuple[list[str], list[str]]:
    """(не работают дольше суток, не проверяются: не простая oneshot)."""
    stale, unsupported = [], []
    for scope in SCOPES:
        mark = " (системная)" if scope == "--system" else ""
        timers = persistent_timers(scope, run)
        for row in sorted(timers, key=lambda row: row["Id"]):
            since = _state_since(row, "failed")
            if since is not None and now - since > DAY_S:
                stale.append(row["Id"] + mark)
        services = sorted({row["Unit"] for row in timers})
        for row in _show(scope, "Id,Type,LogLevelMax", services, run, EXTRA_STEPS):
            name = row["Id"] + mark
            if (row["Type"] != "oneshot" or row["LogLevelMax"] not in LOG_LEVELS_WITH_SUCCESS
                    or any(row.get(step) for step in EXTRA_STEPS)):
                unsupported.append(name)
                continue
            since = service_since(scope, row["Id"], run)
            if since is not None and now - since > DAY_S:
                stale.append(name)
    return stale, unsupported


def main() -> int:
    try:
        stale, unsupported = survey(time.time())
    except (ProbeError, AttributeError, KeyError, TypeError, ValueError) as exc:
        print(f"failed_services: состояние служб неизвестно: {exc}", file=sys.stderr)
        return 2
    # Без дат: текст меняется только вместе с набором служб, и повтор не шлётся.
    parts = [f"{title} ({len(names)}): " + ", ".join(names) for title, names in (
        ("не работают дольше суток", stale),
        ("не проверяются, устройство службы сложнее разового запуска", unsupported)) if names]
    if parts:
        print("; ".join(parts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
