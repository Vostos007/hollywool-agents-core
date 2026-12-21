"""Хук session_cron_guard: CronCreate, который не сработает в пределах 120 минут, отказан — независимо от recurring.

Обещание (ensures), доказанное перебором, а не примерами: для запуска с
закреплёнными минутой и часом, остальные поля `*`, отказ ⇔ до ближайшего
срабатывания больше 120 минут, а recurring не читается (нет, True, False и
любые другие значения — решение одинаково):
- полный перебор refuse — все значения входа (recurring × within);
- решения живого процесса хука для каждого recurring из списка на близкой
  и далёкой цели — одинаковые;
- полный перебор времени суток в день без перевода часов: перечисление минут
  хука в отдельном процессе с TZ=UTC (тот же системный путь, что в работе:
  `astimezone()` без аргумента, пояс процесса) — для каждой из 1440 минут now
  множество целей (час, минута), по которым ответ «сработает», равно
  множеству независимой формулы 1 <= (цель - now) mod 1440 <= 120, плюс
  прямые решения на смещениях 1, 119, 120, 121, 1439, 0 для каждой now;
- границы дат: каждый день 2027 и 2028 (високосный), now 23:30, цель 00:30
  следующего дня с закреплёнными днём и месяцем — срабатывание в окне
  (пропуск), цель через два дня — отказ (в том числе для recurring=True);
- оба перевода часов 2027 Europe/Paris (28.03 и 31.10): перечисление минут
  хука в отдельном процессе с TZ=Europe/Paris (тот же путь, что в работе) —
  против независимого расчёта реальных моментов UTC через fold-семантику
  datetime, не через шаг хука; решения живого процесса хука на явных
  границах (30/120/121 реальных минут, несуществующее стеночное время);
- отдельные правила: `*/10 * * * *` проходит в любую минуту суток (включая
  оба дня перевода часов); `47 0-5 * * *` в 20:25 — отказ для любого
  recurring;
- отрицательный контроль: promise_check, принимающая реализация, падает
  (AssertionError) на каждом сломанном варианте — предел 119, предел 121,
  окно с now+0, полночь без перехода в следующий день, «повторяющиеся
  пропускаются» (refuse читает recurring), перепутанный recurring. Первая
  версия хука (местное время окна — фиксированный сдвиг now, а не системное
  правило) на 28.03.2027 01:30 не видит цель 04:30 (ровно 120 реальных
  минут) — ложный отказ; настоящий хук в том же сценарии, через тот же
  рабочий путь, пропускает — старая версия обязана падать на этих тестах.

Перебором НЕ доказано: полный синтаксис cron (списки, диапазоны, шаги,
N/шаг, dow 7=0 и правило «оба дня ограничены — достаточно одного» проверены
точечными тестами на выбранных значениях, не перебором всех выражений);
переводы часов вне Europe/Paris 2027 (правило системное — пояс задаёт
переменная TZ процесса, проверены точечные сценарии в двух поясах UTC и
Europe/Paris); поведение самого Claude Code (реальный вызов CronCreate,
доставку отказа до модели, срабатывание расписания в простое); установка
записи хука в живые настройки (свой файл install/tests/test_register_hook.py
проверяет только регистрацию).
"""
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "hooks" / "session_cron_guard.py"
sys.path.insert(0, str(REPO / "hooks"))
import session_cron_guard as hook  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
UTC = timezone.utc
PROMISE_LIMIT = 120
PROMISE_BASE = datetime(2027, 6, 15, tzinfo=UTC)  # вторник без перевода часов

RECURRING_INPUTS = (False, True, None, 0, 1, "", "false", [], (), 0.0, 1.0)
WITHIN_INPUTS = (True, False, 0, 1, None, "", [], (), 0.0, 1.0)


# --- драйверы: тот же код хука в отдельном процессе с заданным TZ ----------

_DUMP_CANDIDATES_CODE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from datetime import datetime\n"
    "import session_cron_guard as hook\n"
    "out = {}\n"
    "for iso in json.loads(sys.argv[2]):\n"
    "    now = datetime.fromisoformat(iso)\n"
    "    out[iso] = [[dt.year, dt.month, dt.day, dt.hour, dt.minute]\n"
    "                for dt in hook.candidate_minutes(now, int(sys.argv[3]))]\n"
    "print(json.dumps(out))\n"
)

_DUMP_FIRES_CODE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from datetime import datetime\n"
    "import session_cron_guard as hook\n"
    "pairs = json.loads(sys.argv[2])\n"
    "out = [hook.fires_within(hook.parse_cron(cron), datetime.fromisoformat(iso),\n"
    "                         int(sys.argv[3]))\n"
    "       for cron, iso in pairs]\n"
    "print(json.dumps(out))\n"
)


def _run_driver(code: str, args: list[str], tz: str, timeout: int = 600):
    env = {**os.environ, "TZ": tz}
    return subprocess.run([sys.executable, "-c", code, str(HOOK.parent), *args],
                          capture_output=True, text=True, timeout=timeout, env=env)


def _dump_candidates(nows_iso: list[str], limit: int, tz: str) -> dict[str, list[list[int]]]:
    """Минуты-кандидаты кодом хука в отдельном процессе с данным TZ: {iso: [[Y,M,D,H,MIN], ...]}."""
    r = _run_driver(_DUMP_CANDIDATES_CODE, [json.dumps(nows_iso), str(limit)], tz)
    assert r.returncode == 0 and not r.stderr, r.stderr
    return json.loads(r.stdout)


def _dump_fires(pairs: list[tuple[str, str]], tz: str, limit: int) -> list[bool]:
    """Решения fires_within кодом хука в отдельном процессе с данным TZ, по порядку пар."""
    r = _run_driver(_DUMP_FIRES_CODE, [json.dumps([list(p) for p in pairs]), str(limit)], tz)
    assert r.returncode == 0 and not r.stderr, r.stderr
    return json.loads(r.stdout)


def promise_check(impl) -> None:
    """Проверка обещания (см. docstring модуля); принимает реализацию с refuse,
    parse_cron, candidates(now_min) и fires(fields, now_min); падает AssertionError.

    Сломанная реализация обязана падать на этой же проверке (отрицательный
    контроль), настоящая - проходить целиком.
    """
    for recurring in RECURRING_INPUTS:
        for within in WITHIN_INPUTS:
            assert impl.refuse(recurring, within) == (not within), \
                f"refuse({recurring!r}, {within!r})"

    for now_min in range(1440):
        got = {(dt.hour, dt.minute) for dt in impl.candidates(now_min)}
        expected = {(t // 60, t % 60) for t in range(1440)
                    if 1 <= (t - now_min) % 1440 <= PROMISE_LIMIT}
        assert got == expected, f"множество целей при now={now_min}: {sorted(got ^ expected)[:4]}"
        for offset, expect in ((1, True), (119, True), (120, True),
                               (121, False), (1439, False), (0, False)):
            t = (now_min + offset) % 1440
            fields = impl.parse_cron(f"{t % 60} {t // 60} * * *")
            assert impl.fires(fields, now_min) is expect, \
                f"смещение {offset} при now={now_min}"


@pytest.fixture(scope="module")
def utc_day_dump() -> dict[int, list[datetime]]:
    """Минуты-кандидаты на каждое now суток без перевода часов: отдельный процесс
    с TZ=UTC (тот же системный путь, что в работе хука); лимит на одну минуту
    больше promise-лимита — для сломанного варианта «предел 121»."""
    nows = [(PROMISE_BASE + timedelta(minutes=m)).isoformat() for m in range(1440)]
    raw = _dump_candidates(nows, PROMISE_LIMIT + 1, tz="UTC")
    return {m: [datetime(*t) for t in raw[iso]] for m, iso in zip(range(1440), nows)}


def _impl(dump: dict[int, list[datetime]], *,
          refuse=hook.refuse, window=lambda lst, n: lst[:PROMISE_LIMIT]) -> SimpleNamespace:
    """Реализация для promise_check: candidates/fires над минутами из дампа
    (перечисленными кодом хука в отдельном процессе), окно — срез дампа."""
    def candidates(n):
        return window(dump[n], n)

    def fires(fields, n):
        return any(hook.matches(fields, dt) for dt in candidates(n))

    return SimpleNamespace(refuse=refuse, parse_cron=hook.parse_cron,
                           candidates=candidates, fires=fires)


def test_promise_holds_exhaustively(utc_day_dump):
    """Настоящая реализация проходит проверку обещания целиком."""
    promise_check(_impl(utc_day_dump))


# --- отрицательный контроль: сломанные варианты отвергаются той же проверкой ---

def test_negative_controls_reject_broken_variants(utc_day_dump):
    """Та же проверка обещания обязана падать на каждом сломанном варианте."""
    base_wall = lambda n: PROMISE_BASE + timedelta(minutes=n)  # noqa: E731
    broken = {
        "предел 119": _impl(utc_day_dump,
                            window=lambda lst, n: lst[:PROMISE_LIMIT - 1]),
        "предел 121": _impl(utc_day_dump,
                            window=lambda lst, n: lst[:PROMISE_LIMIT + 1]),
        "окно с now+0": _impl(utc_day_dump,
                              window=lambda lst, n: [base_wall(n)] + lst[:PROMISE_LIMIT]),
        "полночь без перехода": _impl(
            utc_day_dump,
            window=lambda lst, n: [dt for dt in lst[:PROMISE_LIMIT]
                                   if dt.date() == base_wall(n).date()]),
        "повторяющиеся пропускаются": _impl(
            utc_day_dump,
            refuse=lambda recurring, within: recurring is False and not within),
        "перепутанный recurring": _impl(
            utc_day_dump,
            refuse=lambda recurring, within: recurring is True and not within),
    }
    for name, impl in broken.items():
        with pytest.raises(AssertionError):
            promise_check(impl)


# --- границы дат: каждый день 2027 и 2028 (високосный) ---------------------------

def test_date_boundaries_every_day_2027_and_2028():
    days = [date(2027, 1, 1) + timedelta(days=i) for i in range(365)] + \
           [date(2028, 1, 1) + timedelta(days=i) for i in range(366)]
    assert len(days) == 731 and date(2028, 2, 29) in days
    pairs = []
    for day in days:
        now = datetime(day.year, day.month, day.day, 23, 30, tzinfo=UTC)
        near = day + timedelta(days=1)   # цель 00:30 следующего дня: 60 минут
        far = day + timedelta(days=2)    # цель 00:30 через два дня: 1500 минут
        pairs.append((f"30 0 {near.day} {near.month} *", now.isoformat()))
        pairs.append((f"30 0 {far.day} {far.month} *", now.isoformat()))
    results = _dump_fires(pairs, tz="UTC", limit=PROMISE_LIMIT)
    for i, day in enumerate(days):
        within_near, within_far = results[2 * i], results[2 * i + 1]
        assert within_near, f"{day}: 00:30 следующего дня не в окне"
        assert not within_far, f"{day}: цель через два дня попала в окно"
        assert not hook.refuse(False, within_near), f"{day}: близкий разовый отказан"
        assert hook.refuse(True, within_far), f"{day}: далёкий повторяющийся пропущен"


# --- оба перевода часов 2027 Europe/Paris ----------------------------------------

def _paris_occurrence_offsets(day: date) -> dict:
    """(час, минута) -> смещения реальных моментов (минуты от 00:00 UTC дня).

    Независимо от шага хука: момент строится fold-семантикой datetime и
    проверяется обратным переводом (round-trip). Несуществующее время
    (перевод весной) обратный перевод не проходит - его нет в списке;
    двоящееся (осенью) даёт оба момента.
    """
    day_start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    out = {}
    for t in range(1440):
        hour, minute = divmod(t, 60)
        for fold in (0, 1):
            dt = datetime(day.year, day.month, day.day, hour, minute, tzinfo=PARIS, fold=fold)
            moment = dt.astimezone(UTC)
            back = moment.astimezone(PARIS)
            if (back.year, back.month, back.day, back.hour, back.minute) == \
                    (day.year, day.month, day.day, hour, minute):
                offset = int((moment - day_start).total_seconds() // 60)
                if offset not in out.setdefault((hour, minute), []):
                    out[(hour, minute)].append(offset)
    return out


@pytest.mark.parametrize("day", [date(2027, 3, 28), date(2027, 10, 31)])
def test_dst_both_transitions_2027_paris(day):
    """Перевод часов: окно хука (код хука в отдельном процессе с TZ=Europe/Paris —
    тот же путь, что в работе) совпадает с независимым расчётом по fold-моментам.

    now - каждая вторая UTC-минута 00:00-05:58 суток перехода (окно целиком
    внутри суток, полночь не задействована - её проверяет отдельный тест);
    ожидание - реальный момент цели в минутах now+1..now+120 включительно.
    """
    occ = _paris_occurrence_offsets(day)
    day_start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    us = list(range(0, 360, 2))
    nows = [(day_start + timedelta(minutes=u)).isoformat() for u in us]
    raw = _dump_candidates(nows, PROMISE_LIMIT, tz="Europe/Paris")
    for u, iso in zip(us, nows):
        got = {(t[3], t[4]) for t in raw[iso]}
        expected = {hm for hm, offsets in occ.items()
                    if any(1 <= o - u <= PROMISE_LIMIT for o in offsets)}
        assert got == expected, (day, u, sorted(got ^ expected)[:4])
        # прямые решения на границах окна: +1, ровно +120 (включительно), +121
        for delta in (1, 120, 121):
            wall = (day_start + timedelta(minutes=u + delta)).astimezone(PARIS)
            expected_fw = any(1 <= o - u <= PROMISE_LIMIT
                              for o in occ.get((wall.hour, wall.minute), ()))
            fields = hook.parse_cron(f"{wall.minute} {wall.hour} * * *")
            assert any(hook.matches(fields, datetime(*t)) for t in raw[iso]) is expected_fw, \
                (day, u, delta, (wall.hour, wall.minute))


# --- запуск хука отдельным процессом (stdin JSON -> решение) ---------------------

def _run(stdin_text: str, env_extra: dict | None = None,
         hw_now: str = "2027-06-15T12:00:00+02:00"):
    env = {**os.environ, "TZ": "Europe/Paris", "HW_HOOK_TEST": "1", "HW_NOW": hw_now}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(HOOK)], input=stdin_text,
                          capture_output=True, text=True, timeout=30, env=env)


def _cron_create(cron, recurring=False):
    tool_input = {"cron": cron}
    if recurring is not None:
        tool_input["recurring"] = recurring
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": "CronCreate",
                       "tool_input": tool_input})


def _deny_spec(r):
    assert r.returncode == 0 and "Traceback" not in r.stderr, r.stderr
    spec = json.loads(r.stdout)["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    assert spec["permissionDecision"] == "deny"
    return spec


def test_hook_process_denies_far_schedule():
    r = _run(_cron_create("30 23 * * *"))  # 12:00 -> 23:30 = 690 минут
    reason = _deny_spec(r)["permissionDecisionReason"]
    assert "systemd-run --user --unit=<имя> --on-calendar='ГГГГ-ММ-ДД ЧЧ:ММ:00' <скрипт>" in reason
    assert "systemctl --user list-timers | grep <имя>" in reason
    assert "echo rc=$?" in reason
    assert "21.12.2026" in reason
    assert "20 из 55" in reason and "4 из 5" in reason
    assert "config/regular-duties.yaml" in reason


def test_hook_process_window_edges_and_huge_number():
    """Текущая минута и 121-я - отказ; число длиннее предела int() - молчаливый пропуск."""
    for cron in ("0 12 * * *", "1 14 * * *"):
        assert _deny_spec(_run(_cron_create(cron)))["permissionDecision"] == "deny", cron
    for cron in ("1" * 4301 + " * * * *", "*/" + "1" * 4301 + " * * * *",
                 "0-" + "1" * 4301 + " * * * *"):
        r = _run(_cron_create(cron))
        assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), r.stderr[-300:]


def test_fires_within_edges_for_every_minute_of_the_day():
    """Рабочая fires_within (не модель из promise_check) на каждой минуте суток."""
    edges = {0: False, 1: True, 120: True, 121: False}
    pairs, expected = [], []
    for now in range(1440):
        for offset, fires in edges.items():
            t = (now + offset) % 1440
            pairs.append((f"{t % 60} {t // 60} * * *",
                          (PROMISE_BASE + timedelta(minutes=now)).isoformat()))
            expected.append(fires)
    got = []
    for i in range(0, len(pairs), 1000):  # предел длины аргумента процесса
        got += _dump_fires(pairs[i:i + 1000], tz="UTC", limit=PROMISE_LIMIT)
    assert got == expected


def test_hook_process_passes_near_schedule():
    for cron, why in (("30 12 * * *", "через 30 минут"), ("0 14 * * *", "ровно 120"),
                      ("1 12 * * *", "через минуту")):
        r = _run(_cron_create(cron))
        assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), (cron, why, r.stderr)


@pytest.mark.parametrize("recurring", RECURRING_INPUTS)
def test_hook_process_decision_ignores_recurring(recurring):
    """Перебор recurring живым процессом: далёкая цель — отказ, близкая —
    пропуск, одинаково для любого значения (нет, True, False, ...)."""
    far = _run(_cron_create("30 23 * * *", recurring=recurring))
    assert _deny_spec(far)["permissionDecision"] == "deny"
    near = _run(_cron_create("30 12 * * *", recurring=recurring))
    assert (near.returncode, near.stdout, near.stderr) == (0, "", ""), near.stderr


def test_every_ten_minutes_passes_at_every_minute_of_day():
    """`*/10 * * * *` проходит в любую минуту суток — включая оба дня перевода часов."""
    for day in (date(2027, 6, 15), date(2027, 3, 28), date(2027, 10, 31)):
        base = datetime(day.year, day.month, day.day, tzinfo=UTC)
        pairs = [("*/10 * * * *", (base + timedelta(minutes=m)).isoformat())
                 for m in range(1440)]
        fired = _dump_fires(pairs, tz="Europe/Paris", limit=PROMISE_LIMIT)
        bad = [iso for (_, iso), ok in zip(pairs, fired) if not ok]
        assert bad == [], (day, bad[:3])


def test_early_morning_schedule_denied_in_the_evening():
    """`47 0-5 * * *` в 20:25 — отказ для любого recurring (ближайший запуск 00:47)."""
    for recurring in (False, True, None):
        r = _run(_cron_create("47 0-5 * * *", recurring=recurring),
                 hw_now="2027-06-15T20:25:00+02:00")
        assert _deny_spec(r)["permissionDecision"] == "deny", recurring


def test_dst_explicit_boundaries_spring_and_fall():
    """Решения живого процесса хука (TZ=Europe/Paris) на границах переводов.
    Весна 28.03.2027 02:00 CET -> 03:00 CEST; осень 31.10.2027 03:00 CEST -> 02:00 CET."""
    spring = "2027-03-28T01:30:00+01:00"  # 00:30 UTC
    for cron, expect_pass, why in (
            ("0 3 28 3 *", True, "03:00 - 30 реальных минут"),
            ("30 4 28 3 *", True, "04:30 - ровно 120"),
            ("31 4 28 3 *", False, "04:31 - 121"),
            ("30 2 28 3 *", False, "02:30 не существует")):
        r = _run(_cron_create(cron), hw_now=spring)
        if expect_pass:
            assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), (cron, why, r.stderr)
        else:
            assert _deny_spec(r)["permissionDecision"] == "deny", (cron, why)
    fall = "2027-10-31T01:30:00+02:00"  # 23:30 UTC предыдущих суток
    for cron, expect_pass, why in (
            ("15 2 31 10 *", True, "02:15 (первое) - 45 реальных минут"),
            ("30 2 31 10 *", True, "02:30 двоится - 60 и ровно 120"),
            ("0 3 31 10 *", False, "03:00 - 150")):
        r = _run(_cron_create(cron), hw_now=fall)
        if expect_pass:
            assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), (cron, why, r.stderr)
        else:
            assert _deny_spec(r)["permissionDecision"] == "deny", (cron, why)


# --- ошибка первой версии: фиксированный сдвиг вместо системного правила --------

def _first_version_candidates(now: datetime, limit: int):
    """Кандидаты первой версии: местное время окна — часовой сдвиг now
    (`astimezone(tz)`), а не системное правило каждой минуты. Так работала
    candidate_minutes до правки: сейчас остаётся только здесь, для сравнения."""
    tz = now.tzinfo or UTC
    start = now.replace(second=0, microsecond=0)
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    start = start.astimezone(UTC)
    for offset in range(1, limit + 1):
        yield (start + timedelta(minutes=offset)).astimezone(tz)


def test_dst_first_version_fixed_offset_is_caught():
    """28.03.2027 01:30, цель 04:30 — ровно 120 реальных минут. Первая версия
    (сдвиг +01:00 на всё окно) не видит цель — ложный отказ; настоящий хук
    через тот же рабочий путь (процесс, TZ=Europe/Paris) пропускает.
    Старая версия обязана падать на этом сценарии."""
    now = datetime(2027, 3, 28, 1, 30, tzinfo=timezone(timedelta(hours=1)))
    fields = hook.parse_cron("30 4 28 3 *")
    old = any(hook.matches(fields, dt)
              for dt in _first_version_candidates(now, PROMISE_LIMIT))
    assert old is False, "первая версия видела бы цель - сценарий ничего не ловит"
    r = _run(_cron_create("30 4 28 3 *"), hw_now="2027-03-28T01:30:00+01:00")
    assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), (r.stdout, r.stderr)


# --- точечная проверка разбора выражений (не перебором) ---------------------------

def test_parse_cron_shapes():
    assert hook.parse_cron("*/15 0-6 1,15 */2 1-5") == (
        frozenset({0, 15, 30, 45}), frozenset({0, 1, 2, 3, 4, 5, 6}),
        frozenset({1, 15}), frozenset({1, 3, 5, 7, 9, 11}), frozenset({1, 2, 3, 4, 5}))
    assert hook.parse_cron("* * * * 7")[4] == frozenset({0})       # 7 = 0
    assert hook.parse_cron("* * * * *")[4] == frozenset(range(7))  # dow `*` не ограничивает
    assert hook.parse_cron("* * * * 5-7")[4] == frozenset({5, 6, 0})  # 7 = 0 внутри диапазона
    assert hook.parse_cron("0 12 1 * *") == (
        frozenset({0}), frozenset({12}), frozenset({1}),
        frozenset(range(1, 13)), frozenset(range(7)))
    assert hook.parse_cron(5) is None       # не строка
    # N/шаг: от N до конца поля с шагом, а не только N
    assert hook.parse_cron("5/2 0 * * *")[0] == frozenset(range(5, 60, 2))
    assert hook.parse_cron("5/20 0 * * *")[0] == frozenset({5, 25, 45})
    assert hook.parse_cron("0 5/9 * * *")[1] == frozenset({5, 14, 23})


@pytest.mark.parametrize("expr", [
    "", "* * * *", "0 0 * * * *", "60 0 * * *", "0 24 * * *", "0 0 0 * *",
    "0 0 32 * *", "0 0 * 13 *", "0 0 * * 8", "5-3 0 * * *", "*/0 0 * * *",
    "a 0 * * *", "1,,2 0 * * *", "1- 0 * * *", "-5 0 * * *", "1/ 0 * * *",
    "0 0 1-2-3 * *", "0 0 * 1-0 *", "0 0 * * 7-9", "1, 0 * * *",
])
def test_parse_cron_invalid(expr):
    assert hook.parse_cron(expr) is None


def test_matches_rule_and_dow():
    minute_hour = hook.parse_cron("0 12 * * *")
    assert hook.matches(minute_hour, datetime(2027, 6, 15, 12, 0))
    assert not hook.matches(minute_hour, datetime(2027, 6, 15, 12, 1))
    assert not hook.matches(minute_hour, datetime(2027, 6, 15, 13, 0))
    assert not hook.matches(hook.parse_cron("0 12 * 2 *"), datetime(2027, 6, 15, 12, 0))
    # 2027-06-15 - вторник (cron dow 2); 16 - среда (3); 17 - четверг (4); 13 - воскресенье (0)
    dom_only = hook.parse_cron("0 12 15 * *")
    assert hook.matches(dom_only, datetime(2027, 6, 15, 12, 0))
    assert not hook.matches(dom_only, datetime(2027, 6, 16, 12, 0))
    dow_only = hook.parse_cron("0 12 * * 3")
    assert hook.matches(dow_only, datetime(2027, 6, 16, 12, 0))
    assert not hook.matches(dow_only, datetime(2027, 6, 17, 12, 0))
    # оба дня ограничены - достаточно одного (обычное правило cron)
    both = hook.parse_cron("0 12 15 * 3")
    assert hook.matches(both, datetime(2027, 6, 15, 12, 0))   # dom совпал
    assert hook.matches(both, datetime(2027, 6, 16, 12, 0))   # dow совпал, dom нет
    assert not hook.matches(both, datetime(2027, 6, 17, 12, 0))  # ни тот ни другой
    assert not hook.matches(both, datetime(2027, 6, 15, 12, 1))
    # dow 7 = воскресенье
    sunday7 = hook.parse_cron("0 12 * * 7")
    assert hook.matches(sunday7, datetime(2027, 6, 13, 12, 0))
    assert not hook.matches(sunday7, datetime(2027, 6, 15, 12, 0))


# --- часы: HW_NOW только в тестовом режиме ----------------------------------------

def test_hook_now_test_clock(monkeypatch):
    monkeypatch.setenv("HW_HOOK_TEST", "1")
    monkeypatch.setenv("HW_NOW", "2027-06-15T12:00:00+02:00")
    assert hook.hook_now() == datetime(2027, 6, 15, 12, 0, tzinfo=PARIS)
    # без пояса или битое значение - молча игнорируется, идёт настоящее время
    for raw in ("2027-06-15T12:00:00", "не дата"):
        monkeypatch.setenv("HW_NOW", raw)
        real = hook.hook_now()
        assert real.tzinfo is not None
        assert abs(real - datetime.now().astimezone()) < timedelta(minutes=5), raw


def test_hook_now_ignores_hw_now_without_test_flag(monkeypatch):
    monkeypatch.delenv("HW_HOOK_TEST", raising=False)
    monkeypatch.setenv("HW_NOW", "2027-06-15T12:00:00+02:00")
    real = hook.hook_now()
    assert real.tzinfo is not None
    assert abs(real - datetime.now().astimezone()) < timedelta(minutes=5)


# --- пропуски: битый вход и чужие инструменты --------------------------------------

@pytest.mark.parametrize("stdin_text", [
    "", "{не json", "[]", "null",
    # другой инструмент - не CronCreate
    json.dumps({"tool_name": "Bash", "tool_input": {"cron": "30 23 * * *", "recurring": False}}),
    # tool_input не словарь
    json.dumps({"tool_name": "CronCreate", "tool_input": "не словарь"}),
    # нет выражения / не строка / неверное выражение (его отвергнет сам инструмент)
    json.dumps({"tool_name": "CronCreate", "tool_input": {}}),
    json.dumps({"tool_name": "CronCreate", "tool_input": {"cron": 5, "recurring": True}}),
    json.dumps({"tool_name": "CronCreate", "tool_input": {"cron": "61 0 * * *"}}),
    json.dumps({"tool_name": "CronCreate", "tool_input": {"cron": "0 0 * *"}}),
    json.dumps({"tool_name": "CronCreate"}),
])
def test_hook_process_skips_broken_or_foreign(stdin_text):
    r = _run(stdin_text)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "" and "Traceback" not in r.stderr
