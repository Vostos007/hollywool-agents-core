#!/usr/bin/env python3
"""night_verdict: утренняя строка итога ночи (#806, контракт — комментарий
11.12; правила по классам — ревью #809, круг 4).

Читатель без состояния: ничего не пишет и не помнит прошлых строк — каждое
срабатывание таймера hw-night-verdict.timer (07:10 и 10:00 Europe/Paris)
собирает итог последней закрывшейся ночи и доставляет одну строку в сток
реестра дел. Дубль допустим.

Обещание доставки — точное, не гарантия: две попытки по расписанию (07:10
и 10:00) плюс OnFailure юнита при отказе стока (код 1). Если обе попытки
пропущены и к включению хоста закрылась следующая ночь, строка за прошлую
ночь не придёт и сигнала об этом нет.

Что читается за ночь N = окно [23:00 накануне, 07:00) Europe/Paris
(night_window: границы календарные по стенке Парижа через ZoneInfo — end
это последние 07:00 <= now, start 23:00 предыдущих календарных суток, в
ночь перевода часов окно длится 7 или 9 часов, а не «минус 8 ч»;
сравнение мгновений — в UTC; key — дата end). Поздний запуск
(Persistent, хост включили днём) отчитывает только последнюю закрывшуюся
ночь: более старые пропуски — заявленное ограничение, строка их не
отчитывает и сигнала о них нет.

Компоненты ночи:
- hollywool-agents needs both nightly shards and the public copy. For every
  split repository, compare the exported files and push results at the current
  main heads. A missing run or a mismatch cannot count as success.
- GitHub `nightly.yml` на main: shopware (route / route, nightly-full),
  hollywool-ru (nightly-full) — обязательные задания по именам, а не «минимум
  N» (живые наборы сверены 11.12: gh run view 48751939604 -R Vostos007/shopware
  и 48751944554 -R Vostos007/hollywool-ru). Список запусков — все страницы
  `runs?branch=main&created=<start>..<end>&per_page=100` (фильтр event не
  ставится: ночной запуск бывает и schedule), берётся последний по created_at
  запуск окна; у КАЖДОГО запуска в окне — валидный положительный int id,
  иначе unknown для репо, не пропуск молча (запуски вне окна id не
  проверяются: они не выбираются); created_at без явной зоны — unknown:
  мгновение неопределимо, UTC не подставляется молча; два запуска с
  одинаковым максимальным created_at — unknown. run_attempt обязателен:
  целый положительный, иначе unknown, единица не подставляется. Задания —
  все страницы `/actions/runs/<id>/attempts/<run_attempt>/jobs?per_page=100`,
  читаются только при зелёном итоге запуска. Зелёный запуск: status ==
  completed И conclusion == success — общий итог самого GitHub, он покрывает
  непрочитанные страницы, дубли имён и расхождения счётчиков — И каждое
  обязательное имя присутствует среди заданий выбранной попытки с conclusion
  success (ловит пропущенный skipped набор при зелёном итоге запуска: skipped
  в строке — «пропущен», нет обязательного — «нет задания <имя>»; итог
  запуска не success — красное с этим итогом). Прочие записи заданий не
  разбираются: ответы GitHub считаются внутренне согласованными. запуск не
  completed — running (его отчитает второе срабатывание в 10:00); нет
  запуска в окне — missing, у hollywool-ru вместо «прогон отсутствует» —
  «не подключён ночной запуск»: его nightly никто не запускает по
  расписанию (cron ни разу не срабатывал, таймер запуска ставится только
  для hollywool-agents), и это НЕ зелёное: его тесты ночью не проверены;
  ошибка gh/JSON — unknown.
- ci-night-shift: ~/.local/state/hw-morning/night.json (домашний каталог из
  passwd, как nightly_dispatch._home). Весь сбор источника идёт под
  call_timeout(): чтение файла — в отдельном потоке с join(timeout), не
  дождались — unknown «нет времени»; НЕТ ФАЙЛА — unknown «нет файла», а не
  missing «прогон отсутствует»: о самом прогоне сказать нечего. Ночь файла —
  по полю started_at (ISO
  UTC момента начала смены; пишет night_shift_run до run_shift), а не по
  mtime; started_at принимается только датой-временем со временем и явным
  смещением (Z или +hh:mm) — иначе unknown. ок — started_at в окне, верхние
  repo (непустая строка) и sha (40 hex) на месте, ровно один шаг step ==
  STEP_FULL (константа night_shift.py) с теми же repo и sha, и result
  is True; result не True — red (в строку — сам result); ошибки чтения,
  включая UnicodeDecodeError и OSError, — unknown этого источника, строка
  всё равно доставляется; нет started_at (старый файл) — unknown «старый
  формат»; started_at вне окна — missing; непонятная структура — unknown.
With HW_NIGHTLY_BATCH set, check all required enabled and active timers before remote
queries. Prefer run-status.json v1 and fall back only when absent to REPORT.md under
~/.local/state/hw-run/night on this host. A missing boot history can be
recovered from that report. A failed or running service keeps its status.
Incomplete iterations, rollbacks and failed regular duties stay visible.
A successful cycle does not establish that a proposed fix shipped.

- hw-run-night.service: `systemctl --user show -p ActiveState -p Result
  -p ExecMainStartTimestamp -p ExecMainExitTimestamp -p ExecMainCode
  -p ExecMainStatus` (systemctl show печатает ExecMainCode числом,
  1 = CLD_EXITED; слово CLD_EXITED тоже принимается). Порядок: сначала
  время старта и окно — «ещё идёт» только для старта в окне; старт вне окна
  (дневной перезапуск, перезагрузка) — missing «нет данных о ночном
  запуске»: не зелёный, честно, без журнала, даже если юнит сейчас активен.
  После ветки running — сначала ЯВНЫЕ признаки отказа: Result != success,
  ExecMainCode != 1 (CLD_EXITED) или ExecMainStatus != 0 — красное
  (снимок после reset-failed — Result=success, ExecMainStatus=1, старт и
  выход в одну секунду — честно красный, а не «неизвестно» из-за равных
  меток); только потом сравнение меток времени выхода как условие зелёного:
  метка выхода не разобрана, свойств нет или выход не позже старта —
  unknown; ActiveState не inactive — red; ок — старт в окне, ActiveState
  inactive, Result=success, ExecMainCode == 1 (CLD_EXITED),
  ExecMainStatus == 0 и выход позже старта.

Любой источник собирается под ОДНОЙ обёрткой: любое исключение (Exception,
включая RecursionError, UnicodeDecodeError, ValueError) — unknown этого
источника с коротким типом ошибки, остальные источники собираются, строка
доставляется; разрозненных except по источникам нет.

Граница доверия: night.json пишет только наш night_shift_run через
json.dump, ответы GitHub считаются внутренне согласованными; повтор ключей
в JSON и подобная порча — вне цели.

Строка: «Ночь <key>: всё зелёное» или «Ночь <key>: НЕ зелёное — <имя>:
<статус> [ссылка]; ...» (для GitHub — html_url запуска); hollywool-ru без
запуска в окне — «не подключён ночной запуск», и это тоже НЕ зелёное: его
тесты ночью не проверены. Каждый компонент в строке ограничен: detail —
через _clip до 200 знаков, ссылка — до 200, общая обрезка 1500 больше не
съедает следующие источники. Перед стоком строка очищается одной функцией:
управляющие символы (включая перевод строки и нулевой байт) заменяются
пробелом, длина
ограничена 1500 символами. Не зелёная ночь — не ошибка юнита: тревога —
сама строка, код 0, если она доставлена.

Бюджет времени: один абсолютный срок программы 240 с (TimeoutStartSec
юнита — 5 мин); одна функция call_timeout() = min(30, deadline - 60 - now)
— верхний предел сбора (20 с для runs, jobs и сверки main), включая systemctl и
чтение night.json (отдельным потоком с join(timeout));
если она <= 0 — вызов не делается, источник unknown «нет времени»: на
доставку остаётся не меньше 60 с, строка всё равно собирается и
доставляется. Доставка получает исходный deadline (time.monotonic):
перед ожиданием замка, show и set hw_duties пересчитывает остаток до
него. --print не зовёт orca вовсе: печать строки без доставки.

Доставка — как у сторожа дел (tools/hw-run/hw_duties.py): реестр
config/regular-duties.yaml через hw_duties.load_registry, затем
deliver_sink; show → merge → set комментария карточки Orca идут под общим
flock (~/.local/state/hw-run/duties/sink.lock) — сторож дел и эта строка
не затирают комментарий друг друга (сторож без срока сохраняет свои
прежние таймауты). Коды выхода: 0 — строка доставлена (или --print);
1 — сток отказал; 2 — неожиданная ошибка самой программы.

Живое время — только в CLI. stdlib + модули репозитория. Денег, заказов и
секретов не касается: чтение GitHub Actions, файла ночи и свойств юнита
плюс одна строка в сток.
"""
from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
# hw_duties — модуль репозитория из tools/hw-run (доставка как у сторожа дел)
if str(REPO_ROOT / "tools" / "hw-run") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tools" / "hw-run"))

from night_shift import STEP_FULL  # noqa: E402
import hw_duties  # noqa: E402
import nightly_dispatch as dispatch  # noqa: E402

TZ = ZoneInfo("Europe/Paris")
WINDOW_END_HOUR = 7
WINDOW_START_HOUR = 23
TOTAL_BUDGET_S = 240.0        # общий срок программы; TimeoutStartSec юнита — 5 мин
DELIVERY_RESERVE_S = 60.0     # минимум, резервируемый на доставку строки
RUN_TIMEOUT_S = 30.0
LINE_MAX_CHARS = 1500         # итоговая строка длиннее не доставляется
CLIP_MARK = "…обрезано"       # видимая пометка обрезки строки
GH_PER_PAGE = 100
GH_MAX_PAGES = 10             # страниц по 100: ночному окну хватает с запасом
DETAIL_LIMIT = 80
COMPONENT_PART_MAX = 200      # detail и ссылка одного компонента в строке

# Обязательные задания последней попытки по именам, а не «минимум N»:
# нет обязательного задания — не зелёное, «нет задания <имя>».
REQUIRED_JOBS = {
    dispatch.DEFAULT_REPO: dispatch.AGENTS_JOBS,
    "Vostos007/shopware": ("route / route", "nightly-full"),
    "Vostos007/hollywool-ru": ("nightly-full", "nightly-heavy"),
}

# Track the known public copy even if discovery fails. A split repository
# can also appear in REQUIRED_JOBS for independent private coverage.
PUBLIC_COPIES = {"Vostos007/hollywool-agents": "Vostos007/hollywool-agents-core"}
SPLIT_CONF = ".github/repo-split.conf"
SPLIT_OWNER = "Vostos007"  # поиск видит только репо того, кем вошёл gh
SPLIT_SEARCH_NAME = "поиск разделённых репо"
SPLIT_QUERY = """query($after: String) { viewer { login repositories(
  first: 100, after: $after, ownerAffiliations: OWNER, privacy: PRIVATE, isArchived: false) {
  pageInfo { hasNextPage endCursor }
  nodes { nameWithOwner object(expression: "main:%s") { ... on Blob { text isTruncated } } } } } }""" % SPLIT_CONF

# его nightly никто не запускает по расписанию: без запуска в окне —
# «не подключён ночной запуск» — НЕ зелёное (решение 11.12)
RU_REPO = "Vostos007/hollywool-ru"

CI_NIGHT_NAME = "ci-night-shift"
HW_RUN_NIGHT_NAME = "hw-run-night"
HW_RUN_NIGHT_UNIT = "hw-run-night.service"

# --- batch-режим установленного хоста (HW_NIGHTLY_BATCH; CI-1228) ------------------------------------
# Monitor the dispatchers, both nightly services and the morning report.
BATCH_TIMERS = (
    "hw-nightly-dispatch.timer",
    "hw-nightly-dispatch-ru.timer",
    "hw-nightly-dispatch-shopware.timer",
    "hw-nightly-refresh.timer",
    "hw-run-night.timer",
    "ci-night-shift.timer",
    "hw-night-verdict.timer",
    "hw-run-duties-check.timer",
    "hollywool-night-recovery.timer",
)
BATCH_TIMERS_NAME = "ночные таймеры"
# Дневной отчёт ночного цикла (пишет tools/hw-run/hw_night.py); предел чтения.
NIGHT_REPORT_MAX_BYTES = 256 * 1024
# Настоящий формат REPORT.md: дата с меткой dry-run, сводка итераций, итог.
REPORT_DATE_RE = re.compile(
    r"^- дата: (\d{4}-\d{2}-\d{2})( \(dry-run: без push и PR\))?$", re.M)
REPORT_ITER_RE = re.compile(
    r"^- итераций: (\d+), принято: (\d+) \(PR opened, dry-run simulated\),"
    r" откатов: (\d+)$", re.M)
REPORT_STOP_RE = re.compile(r"^- итог: (.+)$", re.M)
# Итоги честно завершённой ночи; прочие («не успел до дедлайна», «3 неудачи
# подряд», красная база, таймауты) — частичная ночь.
REPORT_GOOD_STOPS = frozenset({"изменений нет", "кандидатов больше нет",
                               "потолок итераций исчерпан"})

STATUS_OK = "ok"
STATUS_RUNNING = "running"
# Прогон, без которого копия не проверена: шаблон repo-split и имя у hollywool-shopware.
COPY_TESTS = (".github/workflows/preview.yml", ".github/workflows/public-tests.yml")
EXPORT_LAG = timedelta(minutes=30)  # таймер выгрузки ходит раз в 15 минут и работает до трёх
STATUS_MISSING = "missing"
STATUS_RED = "red"
STATUS_UNKNOWN = "unknown"

WORD_RUNNING = "ещё идёт"
WORD_MISSING = "прогон отсутствует"
WORD_NO_FILE = "нет файла"
WORD_NO_NIGHT_DATA = "нет данных о ночном запуске"
WORD_SKIPPED = "пропущен"
WORD_RED = "провален"
WORD_UNKNOWN = "неизвестно"
WORD_NO_TIME = "нет времени"
WORD_NOT_CONNECTED = "не подключён ночной запуск"
WORD_NO_UNIT = "нет юнита"
WORD_NO_UNIT_PROPS = "нет свойств"
WORD_DRY_RUN = "отчёт dry-run"
WORD_BAD_COUNTS = "счётчики противоречивы"
WORD_REPORT_NOT_NIGHT = "отчёт не этой ночи"
WORD_REPORT_MTIME = "mtime отчёта вне окна ночи"
WORD_REPORT_SYMLINK = "отчёт — символьная ссылка"
WORD_REPORT_NOT_FILE = "отчёт — не обычный файл"
WORD_REPORT_TOO_BIG = "отчёт больше предела чтения"
WORD_REPORT_MALFORMED = "сводка отчёта не разобрана"

# Статус-файл ночного прогона (CI-1228): сосед REPORT.md, writer creates it
# 0600; the reader prefers it and parses it against a strict v1 schema.
RUN_STATUS_NAME = "run-status.json"
WORD_STATUS_SYMLINK = "статус — символьная ссылка"
WORD_STATUS_NOT_FILE = "статус — не обычный файл"
WORD_STATUS_PERMS = "права статуса не 0600"
WORD_STATUS_MTIME = "mtime статуса вне окна ночи"
WORD_STATUS_TOO_BIG = "статус больше предела чтения"
WORD_STATUS_BAD = "статус не разобран"
WORD_STATUS_STALE = "статус вне окна ночи"
WORD_STATUS_CONTRADICTORY = "статус противоречив"

# systemd печатает метки старта и выхода в зоне хоста; ночь живёт в
# Europe/Paris, сокращения её зон известны, прочее — честное «неизвестно»
SYSTEMD_TZ_HOURS = {"CET": 1, "CEST": 2, "UTC": 0, "GMT": 0}


# --- общие помощники ------------------------------------------------------------------------------


def _run(argv, timeout=RUN_TIMEOUT_S) -> tuple[int, str, str]:
    """Единственная точка внешних вызовов: gh, systemctl. Тесты её подменяют."""
    argv = [str(a) for a in argv]
    try:
        proc = subprocess.run(argv, timeout=timeout, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace",
                              check=False)
    except subprocess.TimeoutExpired:
        return 124, "", "таймаут"
    except OSError as exc:
        return 127, "", f"{exc.__class__.__name__}: {exc}"
    return proc.returncode, proc.stdout, proc.stderr


class BudgetRunner:
    """Все внешние вызовы программы через один бюджет (240 с). Одна функция
    call_timeout() = min(30, deadline - 60 - now) — верхний предел вызова
    сбора (20 с для runs, jobs и сверки main); <= 0 — вызов не делается
    (rc 124, «нет времени»), источник — unknown «нет времени»: на доставку
    остаётся не меньше 60 с. deadline — абсолютный срок программы
    (time.monotonic): доставка получает исходный deadline и пересчитывает
    остаток перед каждым своим шагом."""

    def __init__(self, budget_s: float = TOTAL_BUDGET_S):
        self._deadline = time.monotonic() + budget_s

    @property
    def deadline(self) -> float:
        """Абсолютный срок программы (time.monotonic), уходит в доставку."""
        return self._deadline

    def call_timeout(self) -> float:
        """Таймаут одного вызова сбора: min(30, deadline - 60 - now) —
        60 с всегда резервируются на доставку строки."""
        return min(RUN_TIMEOUT_S,
                   self._deadline - DELIVERY_RESERVE_S - time.monotonic())

    def run(self, argv) -> tuple[int, str, str]:
        timeout = self.call_timeout()
        if timeout <= 0:
            return 124, "", WORD_NO_TIME
        # Three requests per nightly (runs, jobs, current ref). Keep the
        # original 60 s per repository on slow single-page responses.
        if len(argv) >= 3 and argv[0] == "gh" and (
                "workflows/nightly.yml/runs?" in argv[2] or "/jobs?" in argv[2]
                or argv[2].endswith("/git/ref/heads/main")):
            timeout = min(timeout, 20.0)
        return _run(argv, timeout)


def _now() -> datetime:
    return datetime.now(TZ)


def _to_paris(now: datetime) -> datetime:
    """Naive now считается уже парижским, aware переводится в Paris."""
    return now.astimezone(TZ) if now.tzinfo else now.replace(tzinfo=TZ)


def night_window(now: datetime) -> tuple[datetime, datetime, str]:
    """Окно последней закрывшейся ночи [23:00 накануне, 07:00) Europe/Paris.

    Границы — календарные по стенке Парижа (ZoneInfo): end — последние
    07:00 <= now, start — 23:00 предыдущих календарных суток; в ночь
    перевода часов окно длится 7 или 9 часов, а не всегда 8. Сравнение
    мгновений — в UTC (aware datetime), key — дата end. 07:09 11.12 — ночь
    «2026-12-11», 06:59 11.12 — ещё «2026-12-10»."""
    paris = _to_paris(now)
    end = paris.replace(hour=WINDOW_END_HOUR, minute=0, second=0, microsecond=0)
    if end > paris:
        end = end - timedelta(days=1)
    # сутки назад по календарю и 23:00 по стенке: ZoneInfo сама держит
    # смещение каждой границы (28.03 23:00 CET, 24.10 23:00 CEST)
    start = (end - timedelta(days=1)).replace(
        hour=WINDOW_START_HOUR, minute=0, second=0, microsecond=0)
    return start, end, end.date().isoformat()


def _iso_utc(moment: datetime) -> str:
    """ISO UTC для фильтра created=<start>..<end> в API GitHub."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(value, limit=DETAIL_LIMIT) -> str:
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _clean_line(line: str) -> str:
    """Одна функция очистки итоговой строки перед стоком: управляющие
    символы (Unicode Cc, включая перевод строки и нулевой байт)
    заменяются пробелом, длина — не больше LINE_MAX_CHARS."""
    line = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", line)
    if len(line) > LINE_MAX_CHARS:  # обрезка всегда видна (круг 6)
        line = line[:LINE_MAX_CHARS - len(CLIP_MARK)] + CLIP_MARK
    return line


def _created_at(run) -> datetime | None:
    """created_at из ответа GitHub в aware datetime — только если в строке
    есть явный часовой пояс («…Z» или смещение): без пояса мгновение
    неопределимо, UTC не подставляется молча (None)."""
    raw = run.get("created_at") if isinstance(run, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _component(name: str, status: str, detail=None, url=None) -> dict:
    return {"name": name, "status": status, "detail": detail, "url": url}


# --- GitHub: nightly.yml ----------------------------------------------------------------------------


def _gh_pages(base_url: str, runner: BudgetRunner, list_key: str):
    """Все страницы ответа gh api (per_page=100): (список, None) либо
    (None, причина отказа gh; «нет времени» — когда вызов не делался).
    Порченый ответ (не JSON, не словарь со списком) бросает исключение —
    его ловит общая обёртка сбора источника и отдаёт unknown с типом
    ошибки (граница доверия: ответы GitHub считаются внутренне
    согласованными). Страница короче per_page — последняя; больше
    GH_MAX_PAGES полных страниц — тоже причина: усечённый список молча
    не отдаётся."""
    items: list = []
    for page in range(1, GH_MAX_PAGES + 1):
        rc, out, err = runner.run(["gh", "api", f"{base_url}&page={page}"])
        if rc != 0:
            return None, err or f"gh rc={rc}"
        data = json.loads(out)
        page_items = data[list_key]
        items.extend(page_items)
        if len(page_items) < GH_PER_PAGE:
            return items, None
    return None, f"больше {GH_MAX_PAGES} страниц ответа"


def _verified_reuse(repo, end, runner, required_jobs):
    """A missing run is acceptable only with a fresh, independently checked receipt."""
    night = end.astimezone(TZ).date().isoformat()
    root = _home() / ".local/state/hw-night/agents"
    if not root.is_dir():
        return None
    rc, out, _ = runner.run(["gh", "api", f"repos/{repo}", "--jq", ".id"])
    if rc or not out.strip().isdigit():
        return None
    repo_id = int(out.strip())
    path = root / f"id-{repo_id}" / f"{night}.json"
    receipt = dispatch._read_receipt(path)
    if not receipt or receipt["night"] != night or receipt.get("state") != "reused":
        return None
    rc, sha, _ = runner.run(["gh", "api", f"repositories/{repo_id}/commits/main", "--jq", ".sha"])
    if rc or not dispatch.verified_unchanged_run(f"repositories/{repo_id}", sha.strip(), receipt, runner.run,
                                                  repo, required_jobs):
        return None
    return _component(repo.split("/")[-1], STATUS_OK, "reused", receipt.get("url"))


def _github_component(repo: str, required_jobs: tuple[str, ...],
                      start, end, runner: BudgetRunner) -> dict:
    name = repo.split("/")[-1]
    runs_url = (f"repos/{repo}/actions/workflows/nightly.yml/runs"
                f"?branch=main&created={_iso_utc(start)}..{_iso_utc(end)}"
                f"&per_page={GH_PER_PAGE}")
    runs, error = _gh_pages(runs_url, runner, "workflow_runs")
    if error:
        return _component(name, STATUS_UNKNOWN, error)
    # выбор запуска: окно — по created_at с явной зоной; у каждого запуска
    # В ОКНЕ — валидный положительный int id, иначе unknown для репо, не
    # пропуск молча (запуски вне окна id не проверяются: не выбираются);
    # ничья по максимальному created_at — unknown: «первый попавшийся»
    # был бы произволом
    in_window = []
    for run in runs:
        created = _created_at(run)
        if created is None:
            return _component(name, STATUS_UNKNOWN,
                              "запись запуска без created_at с зоной")
        if start <= created < end:
            run_id = run.get("id")
            if isinstance(run_id, bool) or not isinstance(run_id, int) \
                    or run_id < 1:
                return _component(name, STATUS_UNKNOWN,
                                  "запуск в окне без положительного int id")
            in_window.append((run, created))
    if not in_window:
        if repo == dispatch.DEFAULT_REPO or repo not in REQUIRED_JOBS:
            reused = _verified_reuse(repo, end, runner, required_jobs)
            if reused:
                return reused
        # hollywool-ru: nightly никто не запускает по расписанию (cron ни
        # разу не срабатывал, таймер запуска ставится только для
        # hollywool-agents) — «не подключён ночной запуск» вместо «прогон
        # отсутствует»; это НЕ зелёное (тесты ночью не проверены)
        detail = WORD_NOT_CONNECTED if repo == RU_REPO else None
        return _component(name, STATUS_MISSING, detail)
    best_at = max(created for _run, created in in_window)
    top = [run for run, created in in_window if created == best_at]
    if len(top) > 1:
        return _component(name, STATUS_UNKNOWN,
                          "два запуска с одинаковым created_at")
    best = top[0]
    url = best.get("html_url")
    if not isinstance(url, str):
        url = None
    if best.get("status") != "completed":
        return _component(name, STATUS_RUNNING, url=url)
    conclusion = best.get("conclusion")
    if conclusion != "success":
        # общий итог самого GitHub: с ним не зелёное (он покрывает
        # непрочитанные страницы, дубли имён, расхождения счётчиков) —
        # задания не спрашиваются
        return _component(name, STATUS_RED,
                          WORD_SKIPPED if conclusion == "skipped"
                          else str(conclusion), url)
    attempt = best.get("run_attempt")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        # попытка обязательна: единица молча не подставляется
        return _component(name, STATUS_UNKNOWN,
                          "нет целого положительного run_attempt")
    jobs_url = (f"repos/{repo}/actions/runs/{best['id']}/attempts/{attempt}"
                f"/jobs?per_page={GH_PER_PAGE}")
    jobs, error = _gh_pages(jobs_url, runner, "jobs")
    if error:
        return _component(name, STATUS_UNKNOWN, error, url)
    # зелёное: каждое обязательное имя — среди заданий попытки с conclusion
    # success (ловит пропущенный skipped набор при зелёном итоге запуска);
    # прочие записи заданий не разбираются — общий итог запуска их покрывает
    conclusions = {job.get("name"): job.get("conclusion") for job in jobs}
    reasons = []
    for job_name in required_jobs:
        conclusion = conclusions.get(job_name)
        if conclusion == "success":
            continue
        reason = (f"нет задания {job_name}" if conclusion is None else
                  WORD_SKIPPED if conclusion == "skipped"
                  else str(conclusion))
        if reason not in reasons:
            reasons.append(reason)
    if reasons:
        return _component(name, STATUS_RED, "; ".join(reasons), url)

    # A successful run only proves its own revision. Check the branch last,
    # after fetching all pages of the selected attempt.
    tested = best.get("head_sha")
    if (best.get("head_branch") != "main" or not isinstance(tested, str)
            or not re.fullmatch(r"[0-9a-f]{40}", tested)):
        return _component(name, STATUS_UNKNOWN, "нет проверенной версии main", url)
    for job_name in required_jobs:
        matches = [job for job in jobs if job.get("name") == job_name]
        if (len(matches) != 1 or matches[0].get("head_sha") != tested
                or type(matches[0].get("run_attempt")) is not int
                or matches[0]["run_attempt"] != attempt
                or matches[0].get("status") != "completed"):
            return _component(name, STATUS_UNKNOWN, f"не подтверждено задание {job_name}", url)
    ref, error = _gh_object(f"repos/{repo}/git/ref/heads/main", runner)
    obj = ref.get("object") if isinstance(ref, dict) else None
    current = obj.get("sha") if isinstance(obj, dict) else None
    if (error or not isinstance(current, str) or not re.fullmatch(r"[0-9a-f]{40}", current)
            or obj.get("type") != "commit"):
        return _component(name, STATUS_UNKNOWN, "не удалось сверить текущую main", url)
    if current != tested:
        return _component(name, STATUS_UNKNOWN,
                          f"проверен {tested[:8]}, текущий {current[:8]} не проверен", url)
    if any(dispatch.recovered_after_failure(job) for job in jobs):
        return _component(name, STATUS_OK, "recovered", url)
    return _component(name, STATUS_OK, url=url)


def _gh_object(url: str, runner: BudgetRunner):
    """Один JSON-ответ gh api: (данные, None) либо (None, причина)."""
    rc, out, err = runner.run(["gh", "api", url])
    return (json.loads(out), None) if rc == 0 else (None, err or f"gh rc={rc}")


def _tree(repo: str, sha: str, runner: BudgetRunner):
    """Файлы коммита: ({путь: (режим, blob)}, None) либо (None, причина)."""
    data, error = _gh_object(f"repos/{repo}/git/trees/{sha}?recursive=1", runner)
    if error:
        return None, error
    if data["truncated"]:
        return None, "GitHub отдал неполный список файлов"
    return {e["path"]: (e["mode"], e["sha"]) for e in data["tree"] if e["type"] != "tree"}, None


def _split_guard():
    """Разбор списка открытых файлов — тот же, что в ежедневной проверке разделения."""
    path = REPO_ROOT / ".github" / "checks" / "split_drift_guard.py"
    spec = importlib.util.spec_from_file_location("split_drift_guard", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _expected_copy(repo: str, copy: str, sha: str, runner: BudgetRunner):
    """Что должно лежать в открытой копии copy для закрытого коммита sha."""
    files, error = _tree(repo, sha, runner)
    if error:
        return None, error
    conf, error = _gh_object(f"repos/{repo}/git/blobs/{files[SPLIT_CONF][1]}", runner)
    if error:
        return None, error
    raw = base64.b64decode(conf["content"])
    keys = dict(line.split("=", 1) for line in raw.decode().splitlines() if "=" in line and line[0] != "#")
    if keys["PUBLIC_REPO"].strip() != copy:  # сменили после поиска или в коде записана старая
        return None, f"в {SPLIT_CONF} указана другая копия: {keys['PUBLIC_REPO']}"
    if (keys.get("SCHEME") or "subtree") == "subtree":  # новый репо: в копию уходит вся папка PREFIX
        prefix = keys["PREFIX"].strip("/") + "/"
        return {path.removeprefix(prefix): file for path, file in files.items() if path.startswith(prefix)}, None
    public_map, _prefix = _split_guard().parse_snapshot_conf(
        raw, {path: mode for path, (mode, _blob) in files.items()})
    return {public: files[source] for public, source in public_map.items()}, None


def _split_pairs(runner: BudgetRunner) -> tuple[dict[str, str], str | None]:
    """Все закрытые репо владельца, у которых на main лежит SPLIT_CONF: ({закрытый:
    открытый}, None). Причина отказа вместо None — список неполон. Нечитаемые настройки
    одного репо поиск остальных не обрывают."""
    pairs: dict[str, str] = {}
    broken: list[str] = []
    after: list[str] = []
    for _page in range(GH_MAX_PAGES):
        rc, out, err = runner.run(["gh", "api", "graphql", "-f", f"query={SPLIT_QUERY}", *after])
        if rc != 0:
            return pairs, "; ".join([*broken, err or f"gh rc={rc}"])
        viewer = json.loads(out)["data"]["viewer"]
        if viewer["login"] != SPLIT_OWNER:
            return pairs, f"gh вошёл не под {SPLIT_OWNER}"
        found = viewer["repositories"]
        for node in found["nodes"]:
            if node["object"] is None:
                continue
            repo = node["nameWithOwner"]
            copies = re.findall(r"(?m)^PUBLIC_REPO=(\S+)\s*$", node["object"].get("text") or "")  # каталог вместо файла: {}
            if node["object"].get("isTruncated") or len(copies) != 1:
                broken.append(f"{repo}: в {SPLIT_CONF} не читается открытая копия")
                continue
            pairs[repo] = copies[0]
        if not found["pageInfo"]["hasNextPage"]:
            return pairs, "; ".join(broken) or None
        after = ["-f", f"after={found['pageInfo']['endCursor']}"]
    return pairs, "; ".join([*broken, "слишком много репо"])


def _run_on_head(repo: str, workflow: str | None, sha: str, events, word: str, name: str,
                 runner: BudgetRunner) -> dict:
    """Последний прогон workflow ровно на вершине main; без workflow — последний прогон
    каждого workflow этой вершины, итог по худшему."""
    runs = []
    for event in events:  # в запросе, а не после: иначе прогоны schedule вытеснят push со страницы
        found, error = _gh_pages(
            f"repos/{repo}/actions/" + (f"workflows/{workflow}/runs" if workflow else "runs") +
            f"?branch=main&head_sha={sha}&event={event}&per_page={GH_PER_PAGE}",
            runner, "workflow_runs")
        if error:
            return _component(name, STATUS_UNKNOWN, error)
        runs += [r for r in found if r["head_sha"] == sha and r["event"] == event]
    if not runs or (workflow is None and not any(r["path"] in COPY_TESTS for r in runs)):
        return _component(name, STATUS_RED, f"{word}: нет прогона на последней версии")
    latest = {r.get("workflow_id"): r for r in sorted(runs, key=lambda r: r["id"])}.values()
    done = [r for r in latest if r["status"] == "completed"]
    for run in done:
        if run["conclusion"] != "success":
            which = "" if workflow else f" ({run.get('name')})"
            return _component(name, STATUS_RED, f"{word}{which}: {run['conclusion']}", run["html_url"])
    for run in latest:
        if run["status"] != "completed":
            return _component(name, STATUS_RUNNING, url=run["html_url"])
    return _component(name, STATUS_OK, url=max(latest, key=lambda r: r["id"])["html_url"])


def _copy_name(repo: str) -> str:
    """Имя строки об открытой копии; у репо с ночным прогоном строк две."""
    name = repo.split("/")[-1]
    return f"{name} (открытая копия)" if repo in REQUIRED_JOBS else name


def _public_copy_component(repo: str, copy: str, runner: BudgetRunner) -> dict:
    """Итог для вершин main, прочитанных в начале: файлы копии ровно те, что задаёт
    список закрытой main, и тесты копии зелёные. Каким путём прошла выгрузка (workflow или
    таймер сервера), неважно: прогон public-export.yml читается, только если файлы
    расходятся, чтобы назвать причину.

    Это снимок, а не обещание о «сейчас»: слияние или перезапуск прогона после чтения
    увидит следующее срабатывание. Повторное чтение вершин нужно для другого: слияние
    посреди проверки не должно выглядеть расхождением, это «ещё идёт»."""
    name = _copy_name(repo)
    heads = []
    for where in (repo, copy):
        head, error = _gh_object(f"repos/{where}/commits/main", runner)
        if error:
            return _component(name, STATUS_UNKNOWN, error)
        heads.append(head["sha"])
        if where == repo:
            merged = datetime.fromisoformat(head["commit"]["committer"]["date"].replace("Z", "+00:00"))
    expected, error = _expected_copy(repo, copy, heads[0], runner)
    if error:
        return _component(name, STATUS_UNKNOWN, error)
    actual, error = _tree(copy, heads[1], runner)
    if error:
        return _component(name, STATUS_UNKNOWN, error)
    differ = {p for p in expected.keys() | actual.keys() if expected.get(p) != actual.get(p)}
    # Прогоны pull_request и schedule не проверяют дерево вершины полным набором.
    result = _run_on_head(copy, None, heads[1], ("push",),
                          "тесты открытой копии", name, runner)
    for where, seen in zip((repo, copy), heads):
        head, error = _gh_object(f"repos/{where}/commits/main", runner)
        if error:
            return _component(name, STATUS_UNKNOWN, error)
        if head["sha"] != seen:
            return _component(name, STATUS_RUNNING)
    if differ:
        if timedelta(0) <= _now() - merged < EXPORT_LAG:
            return _component(name, STATUS_RUNNING)  # выгрузка ещё не успела
        text = f"открытая копия {copy.split('/')[-1]} расходится с main: файлов {len(differ)}"
        export = _run_on_head(repo, "public-export.yml", heads[0], ("push", "workflow_dispatch"),
                              "выгрузка", name, runner)
        if export["status"] == STATUS_RUNNING:
            return export
        reason = f"; {export['detail']}" if export["status"] != STATUS_OK else ""
        return _component(name, STATUS_RED, text + reason, export["url"])
    return result


# --- ci-night-shift: night.json ---------------------------------------------------------------------


def _home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _parse_started_at(raw):
    """started_at (ISO) — принимается только датой-временем со временем и
    явным смещением (Z или +hh:mm): без пояса мгновение неопределимо,
    UTC молча не подставляется (None)."""
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _ci_night_shift_component(start, end, runner: BudgetRunner) -> dict:
    """Весь сбор под call_timeout(): чтение — в отдельном потоке с
    join(timeout), не дождались — unknown «нет времени»; нет файла —
    unknown «нет файла» (о самом прогоне сказать нечего, это не missing);
    прочие ошибки чтения (OSError, не-UTF-8) и не-JSON бросают исключение —
    их ловит общая обёртка сбора источника: unknown с типом ошибки."""
    timeout = runner.call_timeout()
    if timeout <= 0:
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN, WORD_NO_TIME)
    outcome = {}

    def _read():
        try:
            # и поиск дома (getpwuid может зависнуть на NSS) — в потоке под сроком
            path = _home() / ".local" / "state" / "hw-morning" / "night.json"
            outcome["text"] = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            outcome["missing"] = True
        except Exception as exc:  # KeyError, OSError, не-UTF-8 — наружу
            outcome["exc"] = exc

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive():
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN, WORD_NO_TIME)
    if outcome.get("missing"):
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN, WORD_NO_FILE)
    if "exc" in outcome:
        raise outcome["exc"]
    if runner.call_timeout() <= 0:  # разбор тоже под сроком сбора
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN, WORD_NO_TIME)
    data = json.loads(outcome["text"])
    if not isinstance(data, dict):
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN, "не словарь")
    started_raw = data.get("started_at")
    if started_raw is None:
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN, "старый формат")
    started = _parse_started_at(started_raw)
    if started is None:
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN, "started_at не разобран")
    if not start <= started < end:
        return _component(CI_NIGHT_NAME, STATUS_MISSING)
    repo = data.get("repo")
    sha = data.get("sha")
    if not isinstance(repo, str) or not repo:
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN, "нет верхнего repo")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN, "sha не 40 hex")
    steps = data.get("steps")
    if not isinstance(steps, list):
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN, "нет списка шагов")
    fulls = [s for s in steps
             if isinstance(s, dict) and s.get("step") == STEP_FULL]
    if len(fulls) != 1:
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN,
                          f"шагов full: {len(fulls)}")
    full = fulls[0]
    if full.get("repo") != repo or full.get("sha") != sha:
        return _component(CI_NIGHT_NAME, STATUS_UNKNOWN,
                          "шаг full не из этой смены")
    result = full.get("result")
    if result is True:
        return _component(CI_NIGHT_NAME, STATUS_OK)
    return _component(CI_NIGHT_NAME, STATUS_RED,
                      _clip(result) if result else "итог шага full не истинен")


# --- hw-run-night.service ---------------------------------------------------------------------------


def _systemd_prop(out: str, name: str) -> str | None:
    prefix = name + "="
    for line in out.splitlines():
        if line.startswith(prefix):
            return line[len(prefix):]
    return None


def _parse_systemd_time(text: str) -> datetime | None:
    """«Fri 2026-12-11 00:00:00 CET» → aware datetime (смещение — по
    сокращению зоны); незнакомый формат или зона — None, это «неизвестно»."""
    parts = text.split()
    if len(parts) == 4:
        _weekday, date_s, time_s, zone = parts
    elif len(parts) == 3:
        date_s, time_s, zone = parts
    else:
        return None
    hours = SYSTEMD_TZ_HOURS.get(zone)
    if hours is None:
        return None
    try:
        naive = datetime.fromisoformat(f"{date_s}T{time_s}")
    except ValueError:
        return None
    return naive.replace(tzinfo=timezone(timedelta(hours=hours)))


def _hw_run_night_component(start, end, runner: BudgetRunner) -> dict:
    rc, out, err = runner.run(
        ["systemctl", "--user", "show", HW_RUN_NIGHT_UNIT,
         "-p", "ActiveState", "-p", "Result",
         "-p", "ExecMainStartTimestamp", "-p", "ExecMainExitTimestamp",
         "-p", "ExecMainCode", "-p", "ExecMainStatus"])
    if rc != 0:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN,
                          err or f"systemctl rc={rc}")
    active = _systemd_prop(out, "ActiveState")
    result = _systemd_prop(out, "Result")
    started_raw = _systemd_prop(out, "ExecMainStartTimestamp")
    exit_raw = _systemd_prop(out, "ExecMainExitTimestamp")
    main_code = _systemd_prop(out, "ExecMainCode")
    main_status = _systemd_prop(out, "ExecMainStatus")
    if None in (active, result, started_raw, exit_raw, main_code, main_status):
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, "нет свойств юнита")
    # порядок: сначала время старта и окно — «ещё идёт» только для старта
    # в окне, старт вне окна — «нет данных», даже если юнит сейчас активен
    # (дневной перезапуск, перезагрузка); пустая метка — юнит не запускался
    # (после перезагрузки метки пусты), Result=success у незапускавшегося
    # юнита — значение по умолчанию, поэтому старт проверяется раньше итога
    if not started_raw.strip():
        return _component(HW_RUN_NIGHT_NAME, STATUS_MISSING, WORD_NO_NIGHT_DATA)
    started = _parse_systemd_time(started_raw)
    if started is None:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN,
                          f"метка старта не разобрана: {_clip(started_raw, 40)}")
    if not start <= started < end:
        return _component(HW_RUN_NIGHT_NAME, STATUS_MISSING, WORD_NO_NIGHT_DATA)
    if active in ("active", "activating"):
        return _component(HW_RUN_NIGHT_NAME, STATUS_RUNNING)
    # после ветки running — сначала ЯВНЫЕ признаки отказа (Result != success,
    # ExecMainCode != 1/CLD_EXITED, ExecMainStatus != 0): красное; снимок
    # после reset-failed (Result=success, ExecMainStatus=1, старт и выход в
    # одну секунду) честно красный, а не «неизвестно» из-за равных меток;
    # только потом сравнение меток времени выхода как условие зелёного
    if result != "success":
        return _component(HW_RUN_NIGHT_NAME, STATUS_RED, f"Result={result}")
    if main_code.strip() not in ("1", "CLD_EXITED"):
        return _component(HW_RUN_NIGHT_NAME, STATUS_RED,
                          f"ExecMainCode={main_code.strip()}")
    if main_status.strip() != "0":
        return _component(HW_RUN_NIGHT_NAME, STATUS_RED,
                          f"ExecMainStatus={main_status.strip()}")
    # зелёное: ActiveState inactive, выход позже старта, Result=success,
    # ExecMainCode == 1 (CLD_EXITED — systemctl show печатает числом, слово
    # тоже принимается) и ExecMainStatus == 0
    exit_time = _parse_systemd_time(exit_raw) if exit_raw.strip() else None
    if exit_time is None:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, "нет времени выхода")
    if exit_time <= started:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN,
                          "выход не позже старта")
    if active != "inactive":
        return _component(HW_RUN_NIGHT_NAME, STATUS_RED, f"ActiveState={active}")
    return _component(HW_RUN_NIGHT_NAME, STATUS_OK)


# --- batch-режим: таймеры и отчёт ночного цикла ------------------------------------------------------


def _batch_enabled() -> bool:
    """Режим установленного хоста: тот же признак, что у
    nightly_dispatch.batch_jobs (окружение HW_NIGHTLY_BATCH)."""
    return "HW_NIGHTLY_BATCH" in os.environ


def _batch_timers_component(runner: BudgetRunner) -> dict:
    """Одна ограниченная проверка всех обязательных таймеров (до
    удалённых вызовов): systemctl --user show с Id, UnitFileState и
    ActiveState. Юнита нет в ответе или без свойств — unknown; выключен
    (не enabled) или не активен — красное: зелёным не бывает ни то ни другое."""
    rc, out, err = runner.run(
        ["systemctl", "--user", "show", *BATCH_TIMERS,
         "-p", "Id", "-p", "UnitFileState", "-p", "ActiveState"])
    if rc != 0:
        return _component(BATCH_TIMERS_NAME, STATUS_UNKNOWN,
                          err or f"systemctl rc={rc}")
    if any(out.splitlines().count(f"Id={unit}") > 1 for unit in BATCH_TIMERS):
        return _component(BATCH_TIMERS_NAME, STATUS_UNKNOWN, "повтор таймера")
    units: dict[str, dict[str, str]] = {}
    props: dict[str, str] = {}
    for line in out.splitlines():
        if not line.strip():  # юниты разделены пустой строкой
            if props.get("Id"):
                units[props["Id"]] = props
            props = {}
            continue
        key, sep, value = line.partition("=")
        if sep:
            props[key.strip()] = value
    if props.get("Id"):
        units[props["Id"]] = props
    problems: list[str] = []
    unknown_unit = False
    for unit in BATCH_TIMERS:
        unit_props = units.get(unit)
        if unit_props is None:
            problems.append(f"{unit}: {WORD_NO_UNIT}")
            unknown_unit = True
            continue
        file_state = unit_props.get("UnitFileState")
        active = unit_props.get("ActiveState")
        if file_state is None or active is None:
            problems.append(f"{unit}: {WORD_NO_UNIT_PROPS}")
            unknown_unit = True
            continue
        if file_state != "enabled":
            problems.append(f"{unit}: UnitFileState={file_state}")
        if active != "active":
            problems.append(f"{unit}: ActiveState={active}")
    if problems:
        status = STATUS_UNKNOWN if unknown_unit else STATUS_RED
        return _component(BATCH_TIMERS_NAME, status, "; ".join(problems))
    return _component(BATCH_TIMERS_NAME, STATUS_OK)


def _batch_report_path(key: str) -> Path:
    """Дневной отчёт ночного цикла: ~/.local/state/hw-run/night/<дата>/REPORT.md;
    дата папки — дата конца окна (key), сам hw_night ставит её по Парижу."""
    return _home() / ".local" / "state" / "hw-run" / "night" / key / "REPORT.md"


def _batch_status_path(key: str) -> Path:
    """Run status of the night: sibling of REPORT.md in the same date folder."""
    return _batch_report_path(key).with_name(RUN_STATUS_NAME)


def _bounded_read_state(path: Path, outcome: dict, start, end,
                        *, status_file: bool = False) -> None:
    """Bounded read of a night file: no symlink, regular file, owner uid
    (run status additionally requires 0600), mtime inside the night window,
    size limit; text into outcome["text"] or the reason into outcome["detail"]
    (word set follows the file kind). Missing file raises FileNotFoundError."""
    words = ((WORD_STATUS_SYMLINK, WORD_STATUS_NOT_FILE, WORD_STATUS_MTIME,
              WORD_STATUS_TOO_BIG) if status_file else
             (WORD_REPORT_SYMLINK, WORD_REPORT_NOT_FILE, WORD_REPORT_MTIME,
              WORD_REPORT_TOO_BIG))
    if path.is_symlink() or path.parent.resolve() != path.parent:
        outcome["detail"] = words[0]
        return
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as night_file:
        info = os.fstat(night_file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            outcome["detail"] = words[1]
            return
        if status_file and stat.S_IMODE(info.st_mode) != 0o600:
            outcome["detail"] = WORD_STATUS_PERMS
            return
        mtime = datetime.fromtimestamp(info.st_mtime, timezone.utc)
        if not start <= mtime < end:
            outcome["detail"] = words[2]
            return
        data = night_file.read(NIGHT_REPORT_MAX_BYTES + 1)
        if len(data) > NIGHT_REPORT_MAX_BYTES:
            outcome["detail"] = words[3]
            return
        outcome["text"] = data.decode("utf-8")


def _status_int(value) -> bool:
    """Nonnegative counter: int, never bool."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _status_strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str)
                                           for item in value)


def _status_moment(value, start, end) -> tuple:
    """Offset-aware instant: (moment, False); missing explicit offset — (None, False);
    an instant outside the night window — (None, True)."""
    parsed = _parse_started_at(value)
    if parsed is None:
        return None, False
    parsed = parsed.astimezone(timezone.utc)
    return (parsed, False) if start <= parsed < end else (None, True)


def _run_status_component(text: str, key, start, end) -> dict:
    """The night from run-status.json v1. Strict schema: bool is never a
    version or counter; date/night_key must equal the night key; mode apply;
    started_at/finished_at with explicit offset inside the window, finished null only for
    running (outstanding, never success). Producer-only fields (pid,
    started_ts, finished_ts, report_path) are ignored, paths are never
    followed, arbitrary texts (error, list items) are never echoed.
    running — outstanding; failed/degraded, skips, rollbacks, DLQ, red
    baseline, error — red; clean idle ok — green; malformed, dry-run, stale,
    contradictory — unknown."""
    bad = _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, WORD_STATUS_BAD)
    def unique_fields(items):
        fields = dict(items)
        if len(fields) != len(items):
            raise ValueError("duplicate field")
        return fields

    try:
        status = json.loads(text, object_pairs_hook=unique_fields)
    except ValueError:
        return bad
    if not isinstance(status, dict) or "error" not in status or "finished_at" not in status:
        return bad
    version = status.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        return bad
    if status.get("date") != key or status.get("night_key") != key:
        return bad
    if status.get("mode") != "apply":  # dry-run and other modes are not trusted
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, WORD_DRY_RUN)
    if not all(_status_int(status.get(name)) for name in
               ("accepted", "reverted", "skipped", "dlq_added")) \
            or not _status_strings(status.get("baseline_red")) \
            or not _status_strings(status.get("prs")) \
            or not (status.get("error") is None
                    or isinstance(status.get("error"), str)):
        return bad
    started, outside = _status_moment(status.get("started_at"), start, end)
    if outside:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, WORD_STATUS_STALE)
    if started is None:
        return bad
    run_status = status.get("status")
    finished_raw = status.get("finished_at")
    finished, outside = ((None, False) if finished_raw is None
                         else _status_moment(finished_raw, start, end))
    if outside:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, WORD_STATUS_STALE)
    if run_status == STATUS_RUNNING:
        if finished_raw is not None:
            return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN,
                              WORD_STATUS_CONTRADICTORY)
        return _component(HW_RUN_NIGHT_NAME, STATUS_RUNNING)
    if run_status not in ("ok", "degraded", "failed"):
        return bad
    if finished is None or finished < started:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN,
                          WORD_STATUS_CONTRADICTORY)
    problems = []
    if run_status != "ok":
        problems.append(f"статус: {run_status}")
    if status.get("error") is not None:  # the error text never leaves the file
        problems.append("ошибка ночи")
    for name, word in (("reverted", "откатов"), ("skipped", "пропусков"),
                       ("dlq_added", "в DLQ")):
        if status[name]:
            problems.append(f"{word}: {status[name]}")
    if status["baseline_red"]:
        problems.append(f"база красная: {len(status['baseline_red'])}")
    if problems:
        return _component(HW_RUN_NIGHT_NAME, STATUS_RED, "; ".join(problems))
    return _component(HW_RUN_NIGHT_NAME, STATUS_OK)


def _batch_report_component(key, start, end, runner: BudgetRunner) -> dict:
    """Отчёт ночи решает, что ночь сделала: чтение — в отдельном потоке под
    call_timeout(), файл — обычный, не симлинк, в пределах чтения, mtime в
    окне ночи, дата отчёта — дата ночи по Парижу. Сначала читается соседний
    run-status.json v1 (те же ограничения чтения, права 0600); прежний
    читатель REPORT.md работает только при отсутствии статуса. Dry-run,
    частичный итог, откаты и противоречивые счётчики — красное; нет обоих
    файлов — missing (о работе ночи сказать нечего); порченый формат —
    unknown. Текст файлов в строку не утечёт: только счётчики и итог из
    словаря известных форм."""
    timeout = runner.call_timeout()
    if timeout <= 0:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, WORD_NO_TIME)
    outcome = {}

    def _read():
        try:
            _bounded_read_state(_batch_status_path(key), outcome,
                                start, end, status_file=True)
            outcome["kind"] = "json"
        except FileNotFoundError:
            try:  # no status — the legacy REPORT.md reader, and only then
                _bounded_read_state(_batch_report_path(key), outcome,
                                    start, end)
                outcome["kind"] = "report"
            except FileNotFoundError:
                outcome["missing"] = True
            except Exception as exc:  # OSError, non-UTF-8 — to the outer wrap
                outcome["exc"] = exc
        except Exception as exc:  # OSError, non-UTF-8 — to the outer wrap
            outcome["exc"] = exc

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive():
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, WORD_NO_TIME)
    if outcome.get("missing"):
        return _component(HW_RUN_NIGHT_NAME, STATUS_MISSING, WORD_NO_NIGHT_DATA)
    if "detail" in outcome:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, outcome["detail"])
    if "exc" in outcome:
        raise outcome["exc"]
    if runner.call_timeout() <= 0:  # разбор тоже под сроком сбора
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, WORD_NO_TIME)
    if outcome["kind"] == "json":
        return _run_status_component(outcome["text"], key, start, end)
    text = outcome["text"]
    dates = REPORT_DATE_RE.findall(text)
    if len(dates) != 1:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN,
                          f"{WORD_REPORT_MALFORMED}: строк «дата» {len(dates)}")
    report_date, dry = dates[0][0], bool(dates[0][1])
    if report_date != key:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN,
                          f"{WORD_REPORT_NOT_NIGHT}: {report_date} ≠ {key}")
    iters = REPORT_ITER_RE.findall(text)
    if len(iters) != 1:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN,
                          f"{WORD_REPORT_MALFORMED}: строк «итераций» {len(iters)}")
    total, accepted, reverted = (int(value) for value in iters[0])
    if accepted + reverted > total or not text.startswith("# Ночной цикл hw-run\n"):
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, WORD_BAD_COUNTS)
    stops = REPORT_STOP_RE.findall(text)
    if len(stops) != 1:
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN,
                          f"{WORD_REPORT_MALFORMED}: строк «итог» {len(stops)}")
    if not text.endswith("\n") or text.index("- итераций: ") > text.index("- итог: "):
        return _component(HW_RUN_NIGHT_NAME, STATUS_UNKNOWN, WORD_REPORT_MALFORMED)
    if dry:
        return _component(HW_RUN_NIGHT_NAME, STATUS_RED, WORD_DRY_RUN)
    # частичный итог и откаты видны вместе: подлинные счётчики и причина
    problems = []
    if total > accepted + reverted:
        problems.append(f"незавершённых итераций: {total - accepted - reverted}")
    if re.search(r"^- регулярные дела: (?:сбой запуска|.*\(неуспех\))", text, re.M):
        problems.append("сбой регулярных дел")
    if "- свёртка вердиктов не удалась" in text or "- обзор моделей: шаг не удался" in text:
        problems.append("сбой подготовки ночного цикла")
    stop = stops[0].strip()
    if stop not in REPORT_GOOD_STOPS:
        known = {"3 неудачи подряд", "не успел до дедлайна", "база не определена",
                 "worktree не создан", "collection timeout", "branch timeout",
                 "red test timeout", "baseline pytest timeout (124), deferred until next night",
                 "тесты не запускались: очередь не освободилась, отложено до следующей ночи",
                 "не успел до дедлайна: после тестов базы не осталось времени на исполнителя"}
        problems.append("итог: " + (stop if stop in known else "неподтверждённое завершение"))
    if reverted:
        problems.append(f"итераций: {total}, принято: {accepted}, откатов: {reverted}")
    if problems:
        return _component(HW_RUN_NIGHT_NAME, STATUS_RED, "; ".join(problems))
    return _component(HW_RUN_NIGHT_NAME, STATUS_OK)


def _batch_hw_run_night_component(start, end, key, runner: BudgetRunner) -> dict:
    """Keep live failures and running jobs. Recover missing boot history from disk."""
    live = _hw_run_night_component(start, end, runner)
    if live["status"] not in (STATUS_MISSING, STATUS_OK):
        return live
    return _batch_report_component(key, start, end, runner)


# --- строка и доставка ------------------------------------------------------------------------------


def _status_text(component) -> str:
    status = component["status"]
    if status == STATUS_RUNNING:
        return WORD_RUNNING
    if status == STATUS_MISSING:
        return _clip(component["detail"] or WORD_MISSING, COMPONENT_PART_MAX)
    if status == STATUS_UNKNOWN:
        return f"{WORD_UNKNOWN}: {_clip(component['detail'], COMPONENT_PART_MAX)}"
    if status == STATUS_RED:
        if component["detail"] == WORD_SKIPPED:
            return WORD_SKIPPED
        return f"{WORD_RED}: {_clip(component['detail'], COMPONENT_PART_MAX)}"
    return "зелёный"


def _component_text(component) -> str:
    text = f"{component['name']}: {_status_text(component)}"
    if component["url"]:
        text += f" ({_clip(component['url'], COMPONENT_PART_MAX)})"
    return text


def verdict(now: datetime, runner: BudgetRunner | None = None) -> dict:
    """Итог последней закрывшейся ночи: {key, start, end, components, line};
    start и end — в UTC (мгновения для сравнения)."""
    if runner is None:
        runner = BudgetRunner()
    start, end, key = night_window(now)
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)

    def collect(name: str, source) -> dict:
        """Единственная обёртка сбора источника (правило 2 круга 4): без
        времени (call_timeout() <= 0) — unknown «нет времени», вызов не
        делается; любое исключение (Exception, включая RecursionError,
        UnicodeDecodeError, ValueError) — unknown с коротким типом ошибки;
        остальные источники собираются, строка доставляется."""
        if runner.call_timeout() <= 0:
            return _component(name, STATUS_UNKNOWN, WORD_NO_TIME)
        try:
            return source()
        except Exception as exc:  # одна обёртка на источник — см. docstring
            return _component(name, STATUS_UNKNOWN, type(exc).__name__)

    components = []
    found: dict[str, str] = {}
    batch = _batch_enabled()
    if batch:  # одна ограниченная проверка таймеров до удалённых вызовов
        components.append(collect(BATCH_TIMERS_NAME,
                                  lambda: _batch_timers_component(runner)))

    def search() -> dict:
        pairs, error = _split_pairs(runner)
        found.update(pairs)
        return _component(SPLIT_SEARCH_NAME, STATUS_UNKNOWN if error else STATUS_OK, error)

    def check_copies(pairs) -> None:
        for repo, copy in pairs:
            components.append(collect(
                _copy_name(repo),
                lambda repo=repo, copy=copy: _public_copy_component(repo, copy, runner)))

    check_copies(PUBLIC_COPIES.items())
    targets = dict(REQUIRED_JOBS)
    try:
        targets.update(dispatch.batch_jobs())
    except (OSError, ValueError, RecursionError) as exc:
        components.append(_component("nightly inventory", STATUS_UNKNOWN, type(exc).__name__))
    for repo, required in targets.items():
        components.append(collect(
            repo.split("/")[-1],
            lambda repo=repo, required=required:
                _github_component(repo, required, start, end, runner)))
    components.append(collect(CI_NIGHT_NAME,
                              lambda: _ci_night_shift_component(start, end,
                                                                runner)))
    components.append(collect(HW_RUN_NIGHT_NAME,
                              lambda: (_batch_hw_run_night_component(start, end,
                                                                     key, runner)
                                       if batch else
                                       _hw_run_night_component(start, end,
                                                               runner))))
    # Поиск — последним: медленный GitHub не должен отнять время у проверок выше.
    components.append(collect(SPLIT_SEARCH_NAME, search))
    check_copies((repo, copy) for repo, copy in found.items() if PUBLIC_COPIES.get(repo) != copy)
    # hollywool-ru «не подключён ночной запуск» — тоже причина НЕ зелёного:
    # его тесты ночью не проверены (решение 11.12, заметка наблюдателя)
    not_ok = [c for c in components if c["status"] != STATUS_OK]
    if not_ok:
        line = (f"Ночь {key}: НЕ зелёное — "
                + "; ".join(_component_text(c) for c in not_ok))
    else:
        line = f"Ночь {key}: всё зелёное"
        reused = [c["name"] for c in components if c.get("detail") == "reused"]
        if reused:
            line += f" ({', '.join(reused)}: без изменений, подтверждён прошлый прогон)"
    for item in components:
        if item.get("detail") == "recovered" and item["status"] == STATUS_OK:
            line += f"; {item['name']}: прошёл после повтора"
    return {"key": key, "start": start, "end": end,
            "components": components, "line": _clean_line(line)}


def _deliver(message: str, registry_path=None,
             runner: BudgetRunner | None = None) -> bool:
    """Доставка как у сторожа дел: load_registry + deliver_sink (orca-путь —
    show → merge → set под общим замком sink.lock). Срок программы
    (deadline BudgetRunner) передаётся в deliver_sink: перед ожиданием
    замка, show и set остаток пересчитывается до него; без runner — прежние
    таймауты сторожа. False — сток отказал (включая нечитаемую карточку и
    не взятый замок)."""
    registry = hw_duties.load_registry(registry_path)
    deadline = runner.deadline if runner is not None else None
    try:
        return hw_duties.deliver_sink(registry, None, message,
                                       timeout_s=hw_duties.SINK_TIMEOUT_S,
                                       deadline=deadline)
    except hw_duties.SinkUnreadable as exc:
        print(f"сток: прежний комментарий карточки не прочитан ({exc})",
              file=sys.stderr)
        return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="night_verdict",
        description="Утренняя строка итога ночи: читает GitHub, итог ночной "
                    "смены и hw-run-night, доставляет одну строку в сток "
                    "реестра дел.")
    parser.add_argument("--print", action="store_true",
                        help="только напечатать строку, без доставки "
                             "(ручная проверка)")
    args = parser.parse_args(argv)
    runner = BudgetRunner()
    try:
        data = verdict(_now(), runner=runner)
    except Exception as exc:  # gh, файлы и юнит дают «неизвестно»; сюда
        # попадает только собственный сбой программы
        print(f"ОТКАЗ: {exc}", file=sys.stderr)
        return 2
    print(data["line"])
    if args.print:
        return 0
    try:
        delivered = _deliver(data["line"], runner=runner)
    except hw_duties.DutiesError as exc:
        print(f"реестр доставки не читается: {exc}", file=sys.stderr)
        return 2
    if not delivered:
        print("сток не принял строку: повтор следующим срабатыванием таймера, "
              "отказ будит OnFailure", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
