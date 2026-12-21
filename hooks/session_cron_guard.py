#!/usr/bin/env python3
"""PreToolUse(CronCreate): расписание, которое не сработает в пределах 2 часов.

Замер 21.12.2026 (66 разовых без отменённых и 49 повторяющихся): расписание CronCreate живёт
в памяти чата и срабатывает только при простое сессии. Срок до 2 ч: разовые
11 из 11 и повторяющиеся 0 пропавших из 44; срок 2 ч и больше: разовые —
пропали 20 из 55 (в том числе ночное ревью), повторяющиеся с первым запуском
дальше 2 ч — 4 из 5 не сработали ни разу. Поэтому решение НЕ зависит от
recurring: хук отказывает вызов CronCreate, у которого выражение в пределах
LIMIT_MINUTES не срабатывает ни разу, — recurring (нет, True, False) не
читается.

Выражение - tool_input.cron, 5 полей (минута час день-месяца месяц
день-недели): `*`, числа, списки, диапазоны, шаги; `N/шаг` в поле — от N до
конца поля с шагом (5/20 в минутах = 5, 25, 45), не только N; dow 0-7
(7 = 0). Неверное выражение -> None -> молчаливый пропуск: его отвергнет сам
инструмент.

Окно срабатывания: шаг по UTC, местное время каждой минуты — системное
правило (`moment.astimezone()` без аргумента: пояс и переводы часов берёт у
процесса, в том числе из переменной TZ). Часовой сдвиг стартового момента
(например фиксированный сдвиг `datetime.now().astimezone()`) на окно не
переносится: старт переводится в UTC точно, а каждая минута заново получает
местное время своего момента — перевод часов в окне считается верно
(28.03.2027 01:30, цель 04:30 — ровно 120 реальных минут, не 180).
now - aware, секунды отбрасываются, окно now+1 .. now+limit включительно.

Молчаливый пропуск (rc 0, пусто): битый JSON, другой инструмент, нет
tool_input, нет/не разобрано выражение. Отказ - permissionDecision deny,
как у no_named_subagents.py.

Часы: стартовый момент — локальное время машины (для тестов HW_NOW, ISO с
поясом, только при HW_HOOK_TEST=1, битое значение молча игнорируется); пояс
кандидатов задаёт переменная TZ процесса — тот же путь, что в работе.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

LIMIT_MINUTES = 120

# Границы полей: минута, час, день месяца, месяц, день недели (7 = 0).
_FIELD_BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_FULL_DOM = frozenset(range(1, 32))
_FULL_DOW = frozenset(range(7))

REASON = (
    "CronCreate дальше 2 часов не срабатывает надёжно: расписание живёт "
    "в памяти чата и идёт только при простое сессии (замер 21.12.2026: "
    "разовые — пропали 20 из 55 сроков от 2 часов; повторяющиеся с первым "
    "запуском от 2 часов — 4 из 5 не сработали ни разу). Регулярное дело — "
    "в реестр config/regular-duties.yaml (его выполняет ночной hw-run), "
    "разовое — системный таймер: "
    "systemd-run --user --unit=<имя> --on-calendar='ГГГГ-ММ-ДД ЧЧ:ММ:00' <скрипт>; "
    "скрипт возвращает код самой работы (не echo rc=$? последней строкой); "
    "после постановки прочитать systemctl --user list-timers | grep <имя>, "
    "после срока - результат юнита."
)


def _ascii_int(text: str) -> int | None:
    # Длина ограничена: int() от строки длиннее 4300 цифр бросает ValueError.
    if len(text) <= 9 and text.isascii() and text.isdigit():
        return int(text)
    return None


def _parse_field(text: str, low: int, high: int) -> set[int] | None:
    """Одно поле: `*`, число, диапазон, список таких, шаг после `/`.

    `N/шаг` — от N до конца поля с шагом (5/20 в минутах = 5, 25, 45),
    а не только N; `N-M/шаг` — от N до M; `*/шаг` — всё поле.
    """
    values: set[int] = set()
    for item in text.split(","):
        if not item:
            return None
        base, slash, step_text = item.partition("/")
        step = 1
        if slash:
            step = _ascii_int(step_text)
            if step is None or step < 1:
                return None
        if base == "*":
            start, end = low, high
        else:
            a, dash, b = base.partition("-")
            start = _ascii_int(a)
            if start is None:
                return None
            if dash:
                end = _ascii_int(b)
                if end is None:
                    return None
            elif slash:
                end = high  # N/шаг: до конца поля
            else:
                end = start
        if start < low or end > high or start > end:
            return None
        values.update(range(start, end + 1, step))
    return values


def parse_cron(expr) -> tuple[frozenset[int], ...] | None:
    """5 полей -> (минуты, часы, дни, месяцы, dows); неверное выражение -> None."""
    if not isinstance(expr, str):
        return None
    fields = expr.split()
    if len(fields) != 5:
        return None
    parsed = []
    for text, (low, high) in zip(fields, _FIELD_BOUNDS):
        values = _parse_field(text, low, high)
        if values is None:
            return None
        if high == 7:  # dow: 7 = 0 (воскресенье)
            values = {v % 7 for v in values}
        parsed.append(frozenset(values))
    return tuple(parsed)


def matches(fields, dt: datetime) -> bool:
    """Обычное правило cron: день месяца и день недели оба ограничены - достаточно одного.

    Ограничен = множество значений поля не покрывает его целиком (`*`, `1-31`,
    `*/1` на дне недели не ограничивают - семантика, а не текст поля).
    """
    minutes, hours, doms, months, dows = fields
    if dt.minute not in minutes or dt.hour not in hours or dt.month not in months:
        return False
    dom_ok = dt.day in doms
    dow_ok = (dt.weekday() + 1) % 7 in dows  # cron: воскресенье 0, Python: понедельник 0
    if doms != _FULL_DOM and dows != _FULL_DOW:
        return dom_ok or dow_ok
    return dom_ok and dow_ok


def candidate_minutes(now: datetime, limit: int):
    """Минуты now+1 .. now+limit включительно - шаг по UTC, местное стеночное время
    каждой минуты - системное правило (`astimezone()` без аргумента: пояс и перевод
    часов берутся у процесса, в том числе из переменной TZ).

    Единственная функция перечисления минут: fires_within (и тесты перебором)
    пользуются ею, поэтому окно и его границы описаны один раз. Шаг по UTC
    считает перевод часов верно: каждая реальная минута проверяется ровно один
    раз — двоящиеся стеночные времена встречаются столько раз, сколько
    существуют на самом деле, несуществующие — ни разу. Фиксированный сдвиг
    now (например `datetime.now().astimezone()`) на окно не переносится: старт
    переводится в UTC точно, а каждая минута заново получает местное время
    своего момента (иначе 28.03.2027 01:30 + 120 минут считали бы цель 04:30
    через 180 минут - ложный отказ).
    now - aware datetime, секунды отбрасываются; naive считается UTC.
    """
    start = now.replace(second=0, microsecond=0)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    start = start.astimezone(timezone.utc)
    for offset in range(1, limit + 1):
        yield (start + timedelta(minutes=offset)).astimezone()


def fires_within(fields, now: datetime, limit: int) -> bool:
    """Есть ли совпадение в минутах now+1 .. now+limit включительно."""
    return any(matches(fields, dt) for dt in candidate_minutes(now, limit))


def refuse(recurring, within: bool) -> bool:
    """Отказ: выражение не сработает в окне; recurring не читается
    (нет, True, False - одинаково: замер 21.12 показал то же поведение
    у повторяющихся с первым запуском дальше 2 часов)."""
    return not within


def hook_now() -> datetime:
    """Стартовый момент: aware местное время машины; в тестах HW_NOW (ISO с
    поясом), только при HW_HOOK_TEST=1, битое значение без пояса молча
    игнорируется. Пояс стеночных минут-кандидатов задаёт переменная TZ
    процесса (системное правило в candidate_minutes), а не сдвиг этого
    момента: старт переводится в UTC точно."""
    if os.environ.get("HW_HOOK_TEST") == "1":
        raw = os.environ.get("HW_NOW")
        if raw:
            try:
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is not None:
                    return dt
            except ValueError:
                pass
    return datetime.now().astimezone()


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
    except Exception:
        return 0
    if not isinstance(payload, dict) or payload.get("tool_name") != "CronCreate":
        return 0
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    fields = parse_cron(tool_input.get("cron"))
    if fields is None:
        return 0
    within = fires_within(fields, hook_now(), LIMIT_MINUTES)
    if not refuse(None, within):
        return 0
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": REASON,
        }
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
