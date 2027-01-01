#!/usr/bin/env python3
"""hw-run: bounded job receipts for independently admitted native adapters.

Usage:
  hw_run.py task --agent ID [--model M] [--effort E] [--timeout S] [--start-timeout S]
                 [--slot-wait S] [--stall-timeout S]
                 [--task-mode review|implementation] [--school NAME] [--workdir DIR [--write]]
                 [--plan-only] PROMPT
                 [--reviews-author A] [--review-risk R1,R2]   # проверка ревьюера по риску и семейству
  hw_run.py review-pick --author A [--risk R1,R2] [--kind K] [--codex-limit] [--json]
  hw_run.py status JOB | result JOB | cancel JOB | list
  hw_run.py duties run | check [--registry FILE] [--state-dir DIR] [--sink-cmd CMD]
  hw_run.py health [--json] [--no-card] [--card-cmd CMD] [--card-show-cmd CMD] [--notes-cmd CMD]
                   [--repos LIST] [--home DIR] [--registry FILE]
  hw_run.py review-brief --workdir W --base B --sha S [--level strict|normal] [--json]
  hw_run.py next --workdir W [--pr N --repo owner/name] [--level strict] [--json]
                        — следующий шаг ветки (review/fix/decide/park/wait/merge) по квитанциям
                        и отметкам возвратов hw-review; читает и печатает, ничего не запускает
  hw_run.py notes-pass (--owner O | --repos A/B,C/D) [--min-notes N] [--max-age-days D]
                       [--dry-run] [--json] [--model-cmd CMD] [--gh-cmd CMD]
  hw_run.py review-inbox (ingest | reconcile | reply | exception | status) …
                       — ящик замечаний ревью в PR: приём событий, сверка пропущенного,
                       ответы с квитанциями, блокеры и напоминания
                       (docs/HW_RUN_REVIEW_INBOX.md)

Review limit is the environment (pasta + bwrap), not the program's modes. Named residual risk: the
reviewer holds its own program's token and has a shell and the internet.

An agent's hw-run launch recipe is the `hw_run:` block of its roster.yaml entry (program, models,
effort levels). It is separate from `launch:`, which only starts panels. A model or effort that the
block does not list is refused before anything starts. Dated quota blocks alone permit a
role-compatible, non-paid, non-fast replacement from scoring.fallback; the one paid exception is an
entry marked paid_auto (hermes), under the monthly cap of spend_cap.

Every program runs with its own bypass flags (yolo / dangerously-skip-permissions / --auto /
--approve), in review and in implementation alike (owner decision 28.10). Implementation runs
unwrapped. Review runs the same argv inside pasta + bwrap (private network without the host, system folders
read-only, an empty home, writable job scratch and overlay layers over the program's own folders): the environment limits it, not the
program's modes. No bwrap, no review. Source argument/protocol acceptance is separate from
live provider/task acceptance. hw-run works in any repository: nothing here names a project.

Each job is a folder: request.json, command.json, stdout.txt, stderr.txt, status.json, result.json,
launches.json (source of selection attempts and final).
Model names come from roster.yaml and models.yaml only. codex and claude are ordinary programs
since 30.11.2026 (ADR 0004): the roster role bounds them, a claude worker also needs the last-resort
reason (--claude-worker-reason or an exhausted fallback) and the ≤10% share of implementation runs.
Use the currently authorized native launch route; this wrapper grants no approval or trust.
Every task starts with its school text (approach skill, then the project-rules priority line);
`--school` picks the school, default `ecc` (`--preset` is a transitional alias). Table SCHOOLS,
docs/HW_RUN_PRESETS.md. The kit is the third part of a launch next to the school (#666):
`--kit full` (default) keeps the argv unchanged, `--kit bare` narrows pi's context (no context
files, no skills, no MCP) — for token economy, never for safety (docs/adr/0001). The code kit
(#667) keeps the project rules and narrows pi to the serena and codegraph MCP plus the tdd
skill; the research kit drops every MCP server — web goes through pi's built-in tools
(bash: curl/wget); Tavily is not wired into pi (it needs the owner's key), and rea is a
reverse-engineering kit, not web. A narrow kit
is an explicit orchestrator's choice with the reason recorded (`--kit-reason`, journal field
kit_reason). The school adds its own skills for the mode on top of the kit (#667: matt on
implementation — tdd and implement; no duplicates by id). The guardrails and the ponytail
skill ride the preamble of every kit. The kit is
data in the registry (models.yaml, hw_run_kits) and is recorded in the receipt and the scores
store.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
import contextlib
import contextvars
import copy
import errno
import fcntl
import hashlib
import ipaddress
import itertools
import json
import math
import os
import queue
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import date, timedelta, timezone
from functools import lru_cache
from decimal import Decimal
from pathlib import Path

import yaml

import hw_events  # общий журнал проблем с потолком памяти и диска (README tools/hw-run)
import hw_check  # объявленная проверка после задания-правки: README tools/hw-run
import hw_scores  # тот же каталог: оценки связок «агент+модель+уровень» (docs/HW_RUN_SCORES.md)
import hw_limits
import spend_cap  # денежный журнал платного API OpenAI программы hermes (issue #1124)
import provider_slots
from hw_process import STAT_STARTTIME, process_alive, start_ticks
from hw_redact import LIMIT_WINDOWS_MAX, NO_LIMIT_REPLACEMENT, auto_owner, limit_refusal_message
import hw_switch  # смена модели у идущего pi (rpc): справка в README tools/hw-run
import hw_verdict  # один разбор ответа ревьюера (обычный/строгий путь): README tools/hw-run
import limits as live_limits

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'hw-board'))
import hw_board
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'hw-peers'))
try:
    import hw_peers  # живые заявки hw-board: правило совпадения и чтение общие с гейтом Agent/Task
except Exception:  # сломанная установка (нет tools/hw-peers): проверка заявки уходит в fail-open (stderr)
    hw_peers = None

LIMITS_WIDTH = 180


def _wrap_line(line, width=LIMITS_WIDTH):
    """Строка вывода limits не режется: очищается целиком, затем переносится с тем же отступом
    по границе «; » между заданиями, а без неё по ширине."""
    text = hw_board.visible(line, None)
    if len(text) <= width:
        return [text]
    indent = text[:len(text) - len(text.lstrip(' '))]
    room = max(20, width - len(indent))
    parts = text.lstrip(' ').split('; ')
    parts = [p + ('; ' if i < len(parts) - 1 else '') for i, p in enumerate(parts)]
    rows, cur = [], ''
    for part in parts:
        while len(part) > room:  # нет границы: по ширине
            if cur:
                rows.append(cur)
                cur = ''
            rows.append(part[:room])
            part = part[room:]
        if cur and len(cur) + len(part) > room:
            rows.append(cur)
            cur = ''
        cur += part
    if cur:
        rows.append(cur)
    return [indent + r.rstrip() for r in rows]


def limits_text(lines, limit=40):
    """Вывод limits: fit держит блоки с «!» целиком, длинные строки переносятся, не режутся."""
    return '\n'.join(row for line in live_limits.fit(lines, limit) for row in _wrap_line(line))


# The checkout that holds THIS file (realpath, so a ~/.local/bin symlink resolves to its repo):
# roster and reviewer contract come from the same tree as the code, never from another checkout.
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ROSTER = str(REPO_ROOT / "roster.yaml")
# Job folders are runtime state, not source: outside the checkout, per user.
DEFAULT_JOBS = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "hw-run" / "jobs"
POLL_S = 0.1
_CLI_TERMINATED = False
KILL_GRACE_S = 2.0
# There is no wall-clock ceiling by default: an agent runs for as long as it keeps moving.
# The supervisor samples progress every PROGRESS_CHECK_S seconds (job output, the job folder's
# tree, the working folder's tree — walked over descriptors, no program is run inside them)
# and kills the job only after STALL_TIMEOUT_S seconds with no visible
# progress (reason "stalled"). 1800 s: a long model turn with quiet stretches must not look
# like a hang, and every real step writes somewhere the watch can see. An explicit --timeout
# stays available as a mechanical fuse; --stall-timeout 0 turns the watch off.
STALL_TIMEOUT_S = 1800
PROGRESS_CHECK_S = 30
# Ожидание свободного слота аккаунта (--slot-wait): отдельно от start_timeout_s (время
# старта программы). 0 — отказ сразу, если аккаунт занят; верхняя граница — два часа.
SLOT_WAIT_S = 600
SLOT_WAIT_MAX_S = 7200
AGY_PRINT_TIMEOUT_MARGIN_S = 5
# agy без значения ждёт вечно; это не потолок hw-run, а обязательный аргумент agy: agy refuses
# to start without --print-timeout, so without an explicit ceiling the adapter passes 30 days.
# This is agy's own finite limit, not the hw-run stall threshold.
AGY_NO_LIMIT_S = 30 * 24 * 3600
# One argv string is capped at 128 KiB (MAX_ARG_STRLEN). MAX_PROMPT_BYTES caps a prompt file;
# MAX_FINAL_PROMPT_BYTES caps the preamble plus the task; ANSWER_LIMIT_NOTE is added on top.
MAX_PROMPT_BYTES = 100_000
MAX_FINAL_PROMPT_BYTES = 125_000
# Option values are never echoed into refusals or logs: a mistyped option may be a pasted secret.
SAFE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
# What a roster-supplied model id / native token may look like (provider/model#variant included).
NATIVE_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}")
# Every level hw-run knows. Which of them a model accepts is the `efforts` map of its roster entry;
# a value outside this tuple is refused before launch and never repeated back.
EFFORT_LEVELS = ("off", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
# School skill files, pinned by hash: a changed file is a changed skill (a warning, the job runs
# with the current text). ub-mode is vendored as is (owner 28.10: it was the default until the
# schools, #665); ecc-mode is our short pointer to the shared ECC canon and the default school.
UB_MODE_SKILL = Path(__file__).resolve().parent / "skills" / "ub-mode" / "SKILL.md"
UB_MODE_SKILL_ID = "ub-mode@57a8bdd"
UB_MODE_SKILL_SHA256 = "4120873db2e3681ea9b7de4d7105fc9d3406657c9ada91ce77b9b3c4962f3202"
ECC_MODE_SKILL = Path(__file__).resolve().parent / "skills" / "ecc-mode" / "SKILL.md"
ECC_MODE_SKILL_ID = "ecc-mode@f2ce39c"  # own file: id carries the first signs of its sha256
ECC_MODE_SKILL_SHA256 = "f2ce39c5b37c85dcf8da0122c13451e1599d85417480e07fc4279f43ca89a81a"
MATT_MODE_SKILL = Path(__file__).resolve().parent / "skills" / "matt-mode" / "SKILL.md"
POTETO_MODE_SKILL = Path(__file__).resolve().parent / "skills" / "poteto-mode" / "SKILL.md"
SCHOOL_SKILL_LIMIT = 16_384  # one school text at most: it protects the argv string
# Комплект bare (#666, ADR 0001): скилл ponytail едет в каждый bare-запуск уровнем full —
# файлом (--skill <путь>, грузится и при --no-skills) и текстом в промпт; рядом гардрейлы —
# короткий текст только с перечисленными владельцем правилами (безопасность, запрет push
# в main, запрет удаления gbrain, приоритет правил проекта). Оба закреплены sha256, как
# скиллы школ: изменённый файл — предупреждение, задание идёт с текущим текстом.
PONYTAIL_SKILL = Path(__file__).resolve().parent / "skills" / "ponytail" / "SKILL.md"
PONYTAIL_SKILL_SHA256 = "f518107d8c9ecc115d7987a765c2140659f4dbe661f2a4224edb3367d7f8d236"
PONYTAIL_SKILL_ID = "ponytail@" + PONYTAIL_SKILL_SHA256[:7]
KIT_GUARDRAILS = Path(__file__).resolve().parent / "skills" / "bare-guardrails.md"
KIT_GUARDRAILS_SHA256 = "ecd6a2bacea81355b34c91b2aaaeecdb99e9f69be02255a827503e999d8deb37"
KIT_GUARDRAILS_ID = "bare-guardrails@" + KIT_GUARDRAILS_SHA256[:7]
# Скиллы комплекта «код» (tdd) и школы matt на правках (tdd, implement) (#667): у tdd рядом
# с SKILL.md едут tests.md и mocking.md, на которые он ссылается, поэтому pi грузит папку
# (--skill <путь>, pi docs skills.md: «Pi tells the model where the skill lives»).
TDD_SKILL_DIR = Path(__file__).resolve().parent / "skills" / "tdd"
TDD_SKILL = TDD_SKILL_DIR / "SKILL.md"
TDD_SKILL_SHA256 = "cb01f66bebfaa25fa1f88e6b7e769cd9fd9f35b1120b8563749820738814c927"
TDD_SKILL_ID = "tdd@" + TDD_SKILL_SHA256[:7]
IMPLEMENT_SKILL_DIR = Path(__file__).resolve().parent / "skills" / "implement"
IMPLEMENT_SKILL = IMPLEMENT_SKILL_DIR / "SKILL.md"
IMPLEMENT_SKILL_SHA256 = "6d3fd9e83b8f36e5213854779db49b256a457a7ebb4a503e53fa7dcff696adc3"
IMPLEMENT_SKILL_ID = "implement@" + IMPLEMENT_SKILL_SHA256[:7]
# Скиллы и текстовые части, на которые может ссылаться таблица комплектов в реестре
# (models.yaml, hw_run_kits): имя в таблице -> (путь текста, id, sha256, путь для --skill;
# у tdd и implement это папка скилла, у остальных — сам файл).
KIT_SKILL_FILES = {
    "ponytail": (PONYTAIL_SKILL, PONYTAIL_SKILL_ID, PONYTAIL_SKILL_SHA256, PONYTAIL_SKILL),
    "tdd": (TDD_SKILL, TDD_SKILL_ID, TDD_SKILL_SHA256, TDD_SKILL_DIR),
    "implement": (IMPLEMENT_SKILL, IMPLEMENT_SKILL_ID, IMPLEMENT_SKILL_SHA256, IMPLEMENT_SKILL_DIR),
}
KIT_PROMPT_PARTS = {"guardrails": (KIT_GUARDRAILS, KIT_GUARDRAILS_ID, KIT_GUARDRAILS_SHA256)}
DEFAULT_KIT = "full"  # комплект без --kit: прежнее поведение (argv без изменений)
# Goes after the text of every school. Starts with a plain word, never `-` or `@`: a positional
# prompt that begins that way is read by the CLIs as an option or a file to attach, and SKILL.md
# itself begins with `---`.
SCHOOL_PRIORITY = (
    "Правила проекта (его AGENTS.md/CLAUDE.md, если есть) старше этого скилла; в частности, "
    "никаких прямых push в main — только ветка и PR; лог действий — в ответе.\n"
    "Не удаляй и не отменяй записи в gbrain (delete_page, forget, revert_version и т.п.); "
    "если нашёл несостыковку — опиши её в ответе для оркестратора."
)


def _ub_skill() -> tuple[Path, str, str]:
    """(путь, id, sha256) скилла школы ub. Константы выше остаются их единственным
    определением: таблица ссылается на них, а не копирует значения."""
    return UB_MODE_SKILL, UB_MODE_SKILL_ID, UB_MODE_SKILL_SHA256


def _ecc_skill() -> tuple[Path, str, str]:
    """(путь, id, sha256) скилла школы ecc — из констант, как у ub: их подмена видна сразу."""
    return ECC_MODE_SKILL, ECC_MODE_SKILL_ID, ECC_MODE_SKILL_SHA256


# Школы hw-run (docs/HW_RUN_PRESETS.md; до #665 — пресеты, имена и флаг --preset остались
# псевдонимами): единственное место решения о тексте подхода и конвейере. skill — (путь, id,
# sha256) закреплённого файла (у ub и ecc — функция, читающая константы); pipeline — роли
# конвейера по порядку; roasts — минимум прожарок (раундов ревью Codex до ПРИНЯТО); reviewers —
# ревьюеры, первый всегда codex; docs — где живут документы подхода. Без выбора школы — DEFAULT_SCHOOL.
DEFAULT_SCHOOL = "ecc"
SCHOOLS: dict[str, dict] = {
    "ecc": {
        "skill": _ecc_skill,
        "pipeline": ("plan", "code", "check"),
        "roasts": 1,
        "reviewers": ("codex",),
        "docs": "в коде, тестах и сообщении коммита; ADR — для трудно обратимого выбора",
    },
    "ub": {
        "skill": _ub_skill,
        "pipeline": ("code", "check"),
        "roasts": 1,
        "reviewers": ("codex",),
        "docs": "в коде, тестах и сообщении коммита",
    },
    "matt": {
        "skill": (
            MATT_MODE_SKILL,
            "matt-mode@e80853d",
            "e80853d86b402b3508c9650f30efa2b978d36d626e9f059107082da1d666441b",
        ),
        # Скиллы школы поверх комплекта по режиму (#667, спека #659): на правках — tdd,
        # implement; имена — из KIT_SKILL_FILES. В ревью добавок нет.
        "skills": {"implementation": ("tdd", "implement")},
        "pipeline": ("spec", "slices", "code", "check"),
        "roasts": 1,
        "reviewers": ("codex",),
        "docs": "docs/adr/ или .scratch/<тема>/spec.md, глоссарий",
    },
    "poteto": {
        "skill": (
            POTETO_MODE_SKILL,
            "poteto-mode@75f84f9",
            "75f84f91587968bda969794b78d24c466f5ba1974561676207a5de105c76ae1c",
        ),
        "pipeline": ("goal", "designs", "code", "check"),
        "roasts": 2,
        "reviewers": ("codex", "reviewer"),
        "docs": "сообщение коммита: зачем, что, отвергнутый вариант, чем доказано",
    },
}

# Риски из docs/HW_RUN_PRESETS.md: школу они не выбирают, а добавляют гейты канона.
SCHOOL_RISKS = ("security", "money", "stock", "storefront")
# Признаки правила выбора и их подписи в объяснении; порядок — приоритет правила.
MATT_FEATURES = (
    ("uncertain", "требования не до конца ясны"),
    ("needs_adr", "нужна спека или ADR"),
    ("multi_zone", "правка затронет несколько зон кода"),
)
POTETO_FEATURES = (
    ("new_boundary", "новая граница модулей"),
    ("contested_design", "спорный дизайн без готового решения"),
)


def school_skill_names(school: str, task_mode: str | None) -> tuple[str, ...]:
    """Скиллы школы поверх комплекта для режима (спека #659, #667): без режима и в ревью —
    пусто; имена — из KIT_SKILL_FILES, чужое имя — отказ (таблица школ — код, а не реестр)."""
    names = SCHOOLS[school].get("skills", {}).get(task_mode, ()) if task_mode else ()
    if any(name not in KIT_SKILL_FILES for name in names):
        raise HwRunError(f"школа {school}: skills — имена из {sorted(KIT_SKILL_FILES)}")
    return tuple(names)


def school_risk_gates(risks) -> list[str]:
    """Хвост «+гейт …» объяснения; неизвестное имя — отказ без повтора значения."""
    gates = list(risks or ())
    if any(risk not in SCHOOL_RISKS for risk in gates):
        raise HwRunError("риск должен быть одним из: " + ", ".join(SCHOOL_RISKS))
    return gates


def choose_school(features: dict) -> tuple[str, str]:
    """(школа, объяснение) по правилу выбора из docs/HW_RUN_PRESETS.md, первое совпадение
    побеждает; ветка «иначе» — школа по умолчанию (как запуск без флага). Риск школу не
    меняет: к объяснению добавляется «; +гейт <риск>». Ничего не запускает — выбор остаётся
    за оркестратором (--school)."""
    gates = school_risk_gates(features.get("risk"))
    matt_hits = [label for flag, label in MATT_FEATURES if features.get(flag)]
    sessions = features.get("sessions")
    if sessions is not None:
        if not isinstance(sessions, int) or isinstance(sessions, bool):
            raise HwRunError("sessions должен быть целым числом")
        if sessions > 1:
            matt_hits.append(f"правка займёт больше одной сессии ({sessions})")
    if matt_hits:
        school, reason = "matt", "; ".join(matt_hits)
    else:
        poteto_hits = [label for flag, label in POTETO_FEATURES if features.get(flag)]
        if poteto_hits:
            school, reason = "poteto", "; ".join(poteto_hits)
        else:
            school, reason = DEFAULT_SCHOOL, "малая правка: одна зона, решение известно (школа по умолчанию)"
    if gates:
        reason += "; +гейт " + ", ".join(gates)
    return school, reason


LIMIT_RE = re.compile(
    r"out of usage|rate.?limit|usage limit has been reached|"
    r"(?<!\d:)(?<!\bline )\b429\b|quota|insufficient credits", re.I
)
# Предел частоты — не исчерпанная квота (координатор 23.11.2026: z.ai 1302 при квоте в наличии,
# job-20261123T202516-917bdc): повтор после паузы, агент не переключается, провайдер не помечается
# исчерпанным. Признак ищется только в сообщениях самой программы об ошибке (_error_channel):
# вывод инструментов с теми же словами (в том задании агент читал код со словами «quota» и «429»)
# решает лишь прежнее правило LIMIT_RE. Явные слова исчерпанной квоты в сообщении сильнее.
RATE_LIMIT_CODE_1302_RE = re.compile(r'\\?"code\\?"\s*:\s*\\?"?1302\\?"?(?!\d)')
RATE_LIMIT_RE = re.compile(r"rate.?limit|too many requests|throttl|速率限制|请求频率|\\?\"code\\?\"\s*:\s*\\?\"?1302\\?\"?", re.I)
QUOTA_RE = re.compile(r"out of usage|quota|insufficient credits|usage limit|limit has been reached|"
                      r"credit balance|使用上限", re.I)
RATE_LIMIT_HINT = ("rate limit (предел частоты): повтори того же агента после паузы; "
                   "квота не исчерпана, агента не переключать")
MONTHLY_LIMIT_RE = re.compile(
    r"You've hit your usage limit\b[^\n]*?\bmonthly cycle ends on (\d{2}/\d{2}/\d{4})\b", re.I
)
# z.ai 1308 и аналоги: дата/время сброса в сообщении программы (не в ответе модели).
# Штамп без пояса — UTC+8 (пекинское). Обоснование живым журналом 23.11.2026:
# job-20261123T225053-cff7c3 закончилось 2026-11-24 00:17 Paris (23:17 UTC), 1308
# «reset at 2026-11-24 10:30:50»; окно z.ai — 5 часов. При UTC+8 сброс = 02:30 UTC
# (через 3 ч 14 мин, в пределах 5 ч); при UTC — через 11 ч 14 мин (невозможно для
# 5-часового окна). См. docs/HW_RUN_MODELS.md.
QUOTA_RESET_RE = re.compile(
    r"(?:限额将在|reset\s+at)\s+(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}:\d{2}))?",
    re.I,
)
ZAI_RESET_ZONE = timezone(timedelta(hours=8))  # пекинское время z.ai/BigModel без пояса в штампе
ZAI_WINDOW = timedelta(hours=5)  # заявленное окно квоты z.ai 1308
ZAI_WINDOW_SLACK = timedelta(minutes=15)  # допуск к окну при проверке штампа


def monthly_limit_date(rc, answer, evidence, today):
    """Parse a dated monthly limit from non-answer output only."""
    import datetime

    match = MONTHLY_LIMIT_RE.search(evidence)
    if rc == 0 or answer or not match:
        return None
    try:
        reset = datetime.datetime.strptime(match.group(1), "%m/%d/%Y").date()
    except ValueError:
        return None
    return reset if 0 <= (reset - today).days <= 40 else None
def quota_reset_at(channel: str, now):
    """Момент сброса из сообщения z.ai 1308 («reset at» / «限额将在»).

    Штамп без пояса — UTC+8 (пекинское; обоснование — живой журнал 23.11, см. константы
    выше). Сброс в прошлом (в том числе на более ранней дате) или дальше, чем через
    5 ч 15 мин, — предохранитель: now + 5 ч. None — штампа нет или его дата дальше
    40 суток вперёд (не окно квоты)."""
    import datetime

    match = QUOTA_RESET_RE.search(channel)
    if not match:
        return None
    date_s, time_s = match.group(1), match.group(2)
    try:
        if time_s:
            reset = datetime.datetime.fromisoformat(f"{date_s}T{time_s}").replace(tzinfo=ZAI_RESET_ZONE)
        else:
            reset = datetime.datetime.fromisoformat(f"{date_s}T00:00:00").replace(tzinfo=ZAI_RESET_ZONE)
    except ValueError:
        return None
    if not hasattr(now, "tzinfo") or now.tzinfo is None:
        now = datetime.datetime.combine(now, datetime.time(), tzinfo=datetime.timezone.utc)
    if (reset.date() - now.date()).days > 40:
        return None
    # Предохранитель: сброс в прошлом или дальше окна 5h+15m → now + 5h. Прошлое не
    # отбрасывается проверкой дат: сброс на более ранней (пекинской) дате при now уже
    # следующего дня — тоже прошлое, а не «нет штампа» (возврат Codex, круг 4).
    if reset <= now or reset - now > ZAI_WINDOW + ZAI_WINDOW_SLACK:
        reset = now + ZAI_WINDOW
    return reset


def quota_reset_date(channel: str, today):
    """Дата сброса (совместимость): день из quota_reset_at."""
    import datetime

    now = today if hasattr(today, "date") else datetime.datetime.combine(
        today, datetime.time(), tzinfo=datetime.timezone.utc)
    if not hasattr(now, "tzinfo") or now.tzinfo is None:
        now = datetime.datetime.combine(today, datetime.time(), tzinfo=datetime.timezone.utc)
    at = quota_reset_at(channel, now)
    return None if at is None else at.date()
AUTH_RE = re.compile(
    r"not logged in|(?<!\d:)(?<!\bline )\b401\b|unauthori[sz]ed|login required", re.I
)
MODEL_RE = re.compile(
    r"model_not_found|model \S+ not (?:found|supported)|invalid model selection", re.I
)
# Headless agy without the bypass flag auto-denies a tool permission (live probe 25.10);
# kept so such a denial is named, not hidden as a timeout.
PERMISSION_RE = re.compile(r"headless mode cannot prompt|auto-denied", re.I)
# cursor-agent in a folder it was not told to trust (live 28.10, rc=1).
TRUST_RE = re.compile(r"Do you trust the contents|Pass --trust, --yolo", re.I)

# --- пустое завершение (premature_finish): один автоповтор, честный блокер ---------------------

# Исполнитель кончает ход отказом, не меняя код (живые случаи 30.10, все со status ok).
# Детектор работает только в implementation и только в git-рабочей папке: сравниваются
# снимки HEAD и содержимого изменённых файлов до и после запуска.
PREMATURE_ANSWER_HEAD = 600  # маркер отказа ищется в начале ответа, дальше — это другой ответ
PREMATURE_MAX_S_DEFAULT = 900.0  # вспомогательный порог «мало времени»; переопределяется env
PREMATURE_REFUSAL_RE = re.compile(
    r"не выполнен\w*|не завершен\w*|не удалось|не могу|task (is )?not (done|complete)|could not", re.I
)
# Самоотчёт о частичной работе: код или коммит есть, но начало ответа говорит, что задание
# выполнено частично или исполнитель от него отказался (живой случай job-20261108T102730-99555f:
# коммит на 38 строк и ответ «Задание выполнено частично … ОТКАЗ» со статусом ok).
PARTIAL_SELF_REPORT_RE = re.compile(r"выполнено частично|частично выполнен\w*|ОТКАЗ\s*:", re.I)
# Список признаков тестовых файлов держится в одном месте и пополняется по журналу.
PREMATURE_TEST_PARTS = ("tests",)
PREMATURE_TEST_NAME_RE = re.compile(r"(?:^test_.*)|(?:.*_test\.[^.]+)$")
# Честный блокер: строка, начинающаяся с «Блокер:/Blocker:» (вне код-блоков и цитат),
# и рядом блок фактического вывода (```). Путь «x.py:12» или одиночный бэтик выводом не
# считаются (review Codex #3).
BLOCKER_LINE_RE = re.compile(r"(?:Блокер|Blocker)\s*:", re.I)
BLOCKER_WINDOW_CHARS = 2000  # блок вывода ищется в этом окне после строки блокера
PREMATURE_RETRY_LIMIT = 1  # один автоповтор, константа (не флаг); второй отказ решает координатор
PREMATURE_RETRY_DIFF_CHARS = 4096  # хвост диффа в промпте повтора, после очистки секретов
PREMATURE_RETRY_ANSWER_CHARS = 1024  # начало прошлого ответа в промпте повтора

# --- задача и владелец задания (план task-owner, решение А) ------------------------------------

TASK_ID_RE = re.compile(r"[A-Za-z0-9-]{1,80}")
OWNER_RE = re.compile(r"[a-z]+:[A-Za-z0-9._-]{1,64}")
# Вердикт проверки и его якорная строка разбираются в hw_verdict (одна функция для hw-run,
# hw_accept и координатора); здесь только наблюдение ответа задания.
# Очередь на общий замок задач: соседний запуск с долгой подготовкой не роняет остальных
# (раньше отказывали уже через 10 с). Ровно 45 с, а не больше: плагин hw-run ищет задание
# FIND_TIMEOUT_S = 60 с (tools/hw-run/wrap/hw_run_view.py) и сдаётся
# с rc=3, поэтому замок обязан освободиться с запасом раньше этого окна — иначе плагин
# теряет живое задание; тест test_hw_run_start_lock.py не даёт развести значения молча.
TASKS_LOCK_WAIT_S = 45.0
HANDOFF_LOCK_WAIT_S = 5.0
# Рабочая папка задачи — один репозиторий или worktree. Папка с целой россыпью вложенных
# git-репозиториев первого уровня (пример: общий каталог всех проектов) — не рабочая папка:
# её обход на старте занимает минуты. Больше этого числа — отказ до замка с подсказкой.
WORKDIR_MAX_NESTED_REPOS = 8


def cursor_trust_hint(cwd) -> str:
    return (
        "cursor-agent reports the folder as untrusted although --trust is passed. The owner runs "
        f"`cursor-agent` once interactively in {cwd} and confirms trust."
    )


AGY_TIMEOUT_MARK = "print timeout"
# Native policy/config is never replaced by a wrapper permission JSON.
ADAPTER_ENV = {}

# Programs hw-run can start. codex and claude joined on 30.11.2026 (ADR 0004): their roster
# routes are bounded by role (check_route_role), a claude worker also by the last-resort rule and
# the prospective share (claude_worker_share in hw_scores). hermes joined on 23.12.2026
# (issue #1124): платный API OpenAI, только воркер, деньги — spend_cap под потолком месяца.
# No program is banned by name.
HW_RUN_CLIS = ("pi", "cursor-agent", "opencode2", "agy", "codex", "claude", "hermes")
ROLE_CHECKED_CLIS = ("codex", "claude", "hermes")  # роль — только своя: у hermes нет и песочницы ревью

# `hw-run task --agent auto`: авто-выбор связки (агент, модель, уровень) по лестнице и оценкам —
# тот же выбор, что печатает `hw-run suggest`. Идентификатор живёт только в этом смысле;
# агента с таким id в roster нет, до roster он никогда не доходит (см. _resolve_auto_agent).
AUTO_AGENT_ID = "auto"


def model_registry():
    """orchestration/model_registry.py of this checkout: the one canonical model registry."""
    import importlib

    folder = str(Path(__file__).resolve().parents[2] / "orchestration")
    if folder not in sys.path:
        sys.path.insert(0, folder)
    return importlib.import_module("model_registry")


# Общий мотор обёртки (ADR 0005): просмотрщик живёт в tools/hw-run/wrap; входы плагина
# Claude (tools/claude-plugins/hw-run/scripts) — тонкие слои над ним.
WRAP_VIEW = REPO_ROOT / "tools" / "hw-run" / "wrap" / "hw_run_view.py"


def hw_run_view():
    """hw_run_view.py общего мотора hw-run этого чекаута (tools/hw-run/wrap): один набор
    правил очистки. Тот же redact() чистит stderr и поля вердикта у плагина; второй копии
    правил нет (review Codex #1: своя упрощённая копия пропускала второе присваивание в
    строке и продолжения многострочного значения). Загрузка только из доверенного файла
    этого чекаута."""
    import importlib.util

    path = WRAP_VIEW
    try:
        spec = importlib.util.spec_from_file_location("_hw_run_trusted_view", path)
        if spec is None or spec.loader is None:
            raise ImportError("missing loader")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception as exc:
        raise CleanerUnavailable(f"очиститель секретов недоступен: {path}: {type(exc).__name__}; автоповтор отменён") from exc


def _school_skill(school: str) -> tuple[Path, str, str]:
    """(путь, id, sha256) скилла школы из таблицы; у ub запись-функция читает константы
    при каждом обращении, поэтому подмена констант в тестах видна."""
    skill = SCHOOLS[school]["skill"]
    return skill() if callable(skill) else skill


def pinned_text(path: Path, sha256_hex: str, label: str, warnings: list | None = None, *, emit: bool = True) -> str:
    """A pinned text file (a school skill, a kit skill or the kit guardrails) as pinned. A changed
    file is a warning (stderr + `warnings`), the job runs with the current text; a missing file is
    a warning too and the job runs without that part. The size limit stays: it protects the argv
    string."""
    try:
        data = read_regular_bytes(path, SCHOOL_SKILL_LIMIT)
    except HwRunError as exc:
        _warn(warnings, f"{label} unusable ({exc}); the task runs without the skill preamble", emit=emit)
        return ""
    if hashlib.sha256(data).hexdigest() != sha256_hex:
        _warn(warnings, f"{label} differs from the vendored copy pinned in hw_run.py; "
                        "running with the current text", emit=emit)
    return data.decode("utf-8")


def skill_text(school: str = DEFAULT_SCHOOL, warnings: list | None = None, *, emit: bool = True) -> str:
    """The school skill as pinned (см. pinned_text: контракт тот же)."""
    path, _skill_id, sha256_hex = _school_skill(school)
    return pinned_text(path, sha256_hex, f"{school}-mode skill", warnings, emit=emit)


def _warn(warnings: list | None, message: str, *, emit: bool = True) -> None:
    """A warning blocks nothing: it goes to stderr and into the result's `warnings`."""
    if emit:
        print(f"hw-run warning: {message}", file=sys.stderr)
    if warnings is not None and message not in warnings:
        warnings.append(message)


def load_skill_preamble(cli: str = "", warnings: list | None = None, school: str = DEFAULT_SCHOOL, *, emit: bool = True, kit: str = DEFAULT_KIT, task_mode: str | None = None) -> str:
    """Every program gets the school text itself; ponytail rides every kit (решение 28.11),
    the kit adds its own prompt parts on top (#666), the school adds its own skills for the
    mode (#667: у matt на правках — tdd и implement).
    pi's `--skill` only lists the skill's description and path in the prompt; the body would
    reach the model only if it chose to read the file."""
    text, _delivered = _skill_preamble(cli, warnings, school, emit=emit, kit=kit, task_mode=task_mode)
    return text


def _skill_preamble(cli: str, warnings: list | None, school: str, *, emit: bool, kit: str,
                    task_mode: str | None = None) -> tuple[str, list[str]]:
    """(преамбула, id доставленных скиллов): текст школы, её скиллы для режима (#667: matt
    на правках — tdd, implement; текстом, как сам текст школы), ponytail (решение владельца
    28.11: «ponytail входит в каждый комплект», спека #659: «правила безопасности и ponytail
    в преамбуле есть всегда»), затем части комплекта из таблицы реестра (у full их нет).
    Каждый скилл идёт заголовком со своим id; скилл с уже доставленным id второй раз не
    едет (дублей нет); пустая преамбула — когда не доехало ничего (недоступный файл школы
    и пустой комплект)."""
    parts: list[str] = []
    delivered: list[str] = []
    text = skill_text(school, warnings, emit=emit)
    if text:
        parts.append(f"{school}-mode skill, vendored as {_school_skill(school)[1]}:\n\n"
                     f"{text.strip()}\n\n{SCHOOL_PRIORITY}\n\n")
        delivered.append(_school_skill(school)[1])
    for name in school_skill_names(school, task_mode):
        path, skill_id, sha, _load = KIT_SKILL_FILES[name]
        if skill_id in delivered:
            continue  # скилл уже едет (например tdd комплектом «код»): текст один раз
        label = skill_id.split("@")[0] + " skill"
        body = pinned_text(path, sha, label, warnings, emit=emit)
        if not body:
            continue  # не доехавший файл — предупреждение уже записано, без пустого заголовка
        parts.append(f"{label}, vendored as {skill_id}:\n\n{body.strip()}\n\n")
        delivered.append(skill_id)
    ponytail_path, ponytail_id, ponytail_sha, _load = KIT_SKILL_FILES["ponytail"]
    ponytail_label = ponytail_id.split("@")[0] + " skill"
    ponytail_text = pinned_text(ponytail_path, ponytail_sha, ponytail_label, warnings, emit=emit)
    if ponytail_text:  # как у школы: не доехавший файл — предупреждение и части без пустого заголовка
        parts.append(f"{ponytail_label}, vendored as {ponytail_id}:\n\n{ponytail_text.strip()}\n\n")
        delivered.append(ponytail_id)
    for label, part_id, body, is_skill in kit_prompt_parts(cli, kit, warnings, emit=emit):
        if is_skill and part_id in delivered:
            continue  # ponytail уже едет в каждом комплекте: без дубля текста
        if not body:
            continue  # не доехавший файл — предупреждение уже записано, без пустого заголовка
        parts.append(f"{label}, vendored as {part_id}:\n\n{body.strip()}\n\n")
        if is_skill:
            delivered.append(part_id)
    return ("".join(parts) + "---\n\n" if parts else ""), delivered


def _school_of(receipt: dict) -> str:
    """Школа задания по его квитанции (status, result, request): поле school; у заданий,
    записанных пресетами, — поле preset (прежнее имя школы); у более старых — ub: тогда текст
    ub-mode шёл в каждый запуск."""
    return receipt.get("school") or receipt.get("preset") or "ub"


def _school_fields(receipt: dict) -> dict:
    """Поля школы для квитанции: school и его прежнее имя preset несут одно значение
    (переходный период #665: читатели старого формата находят preset на месте)."""
    school = _school_of(receipt)
    return {"school": school, "preset": school}


def _with_school(receipt: dict) -> dict:
    """Единая нормализация прочитанной квитанции для status, list и result (#665):
    preset — прежнее имя school; у записей до школ обоих полей нет — ub (до пресетов
    ub-mode шёл в каждый запуск)."""
    return {**receipt, **_school_fields(receipt)}


def effort_contract(requested, token, observed):
    """requested = hw-run level; token = what the CLI was given for it; observed = what it reported."""
    match = None if requested is None or observed is None else token == observed
    return {
        "requested_effort": requested,
        "native_effort_token": token,
        "observed_effort": observed,
        "effort_match": match,
    }


PROOF_TIMEOUT_S = 30
DEFAULT_AGY_DB_DIR = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
# Where agy 1.5.23 records the model it ran: the gen_metadata row's generation-setup entry
# (protobuf field 3) carries the generating model id at subfield 28 (live decode 03.12).
AGY_GEN_SETUP_FIELD = 3
AGY_GEN_MODEL_FIELD = 28
# opencode2 2.4.1 `session export` may print this human line after the JSON body (live fixture).
_OPENCODE_EXPORT_TAIL_RE = re.compile(r"\s*Exported session ses_[A-Za-z0-9_-]+\s*\Z")
# These print one JSON body at the very end, so "no output yet" is not a failed start.
HERMES_REFUSED_TRIES = 2  # отказал Hermes-замена — второй план строится уже без него
# Причина отказа Hermes в этом задании: подбор замены (_hermes_fallback_reason) его больше не предлагает.
_HERMES_REFUSED: contextvars.ContextVar[str | None] = contextvars.ContextVar("hermes_refused", default=None)
HERMES_SPEND_CHECK_S = 5.0  # шаг надзора за расходом задания hermes (issue #1124)
HERMES_MISSES = 6  # столько чтений подряд база может не ответить после первого удачного
NO_EARLY_OUTPUT = {"agy", "cursor-agent", "hermes"}  # hermes chat -Q печатает ответ только в конце
# pi gets every built-in tool, MCP stays on, and `--approve` answers the project-trust question
# (owner decision 28.10). `codemode` is named because MCP servers default to codemode
# exposure (pi docs mcp.md): `--tools` without it leaves codegraph/serena/graphify/gbrain undeclared.
# Review and implementation run the same argv; review is limited by the environment (bwrap below).
PI_TOOLS = ("read", "grep", "find", "ls", "bash", "edit", "write", "codemode")
# Discovered extensions are off: the lane guard pi_jev.ts blocks every non-read bash call in a tree
# without GUARD_POLICY.json and JEV_PI=off does not lift that (28.10 live check). Only pi's own
# built-in MCP/codemode extensions are loaded back (pi docs cli.md: `pi -ne -e builtin:mcp`).
PI_BUILTIN_EXTENSIONS = ("builtin:mcp", "builtin:codemode", "builtin:tool-search")


def read_regular_bytes(path: Path | str, limit: int, *, dir_fd: int | None = None) -> bytes:
    """Bounded nonblocking read from the same descriptor that passed fstat. Relative to a
    directory descriptor, require a basename and refuse any file with other links."""
    if dir_fd is not None and (Path(path).name != str(path) or str(path) == ".."):
        raise HwRunError("input is not a basename")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError as exc:
        raise HwRunError(f"input is not a regular file ({exc.strerror})") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (dir_fd is not None and info.st_nlink != 1):
            raise HwRunError("input is not a regular file")
        chunks, total = [], 0
        while total <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(fd)
    if total > limit:
        raise HwRunError(f"input too big: more than {limit} B")
    return b"".join(chunks)


def read_prompt_file(path: Path | str, limit: int = MAX_PROMPT_BYTES) -> str:
    """Prompt text from a regular file of at most `limit` bytes."""
    data = read_regular_bytes(path, limit)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HwRunError("prompt file is not UTF-8 text") from exc


# Готовое прежде своего (владелец 24.09 и 15.12: «искать решения вместо того чтобы самим делать»).
# Ищет координатор до задания: у исполнителей нет Tavily. Это напоминание честному координатору, а не
# защита от обхода: Markdown не разбирается, блоки кода не отличаются от текста. Раздел — от строки
# заголовка до следующей строки, начинающейся с «## ».
PRIOR_ART_HEAD = re.compile(r"^ {0,3}#{2,6}[ \t]*(?:готовые решения|prior art)\b.*$", re.IGNORECASE | re.MULTILINE)
PRIOR_ART_END = re.compile(r"^ {0,3}##[ \t]", re.MULTILINE)
PRIOR_ART_LINK = re.compile(r"https?://[^\s/()<>]", re.IGNORECASE)
# Ниже — по разделу, сведённому в одну строку: переносы и абзацы внутри него не важны.
PRIOR_ART_NONE = re.compile(r"не найдено|none found", re.IGNORECASE)
PRIOR_ART_QUERY = re.compile(r"""["'`«“”„‘’‹:](.*)""")  # всё после первой кавычки или двоеточия
PRIOR_ART_NA = re.compile(r"(?:не применимо|n/a)[*_ ]*:(.*)", re.IGNORECASE)
PRIOR_ART_HELP = ("в задании на правку нет раздела «## Готовые решения» с результатом поиска: дай ссылку "
                  "на найденное решение, или «не найдено» и запросы в кавычках, или «не применимо: причина». "
                  "Искать: свой код и gbrain, Context7, WebSearch, Tavily basic (бюджет — docs/tavily.md в каноне)")

# Решение владельца 24.12.2026: задание на правку называет файлы и границы, ответ исполнителя —
# до 1500 знаков. Предупреждение не отклоняет запуск; граница ответа — часть задания исполнителя
# (по строке на попытку), у review и check ничего не добавляется: их вердикт читают программы.
ANSWER_LIMIT_NOTE = "Ответ — до 1500 знаков; длинное клади в файл в рабочей папке и дай путь."
TASK_FILES_HELP = "предупреждение: в задании не назван ни один файл или папка — назови файлы и границы"
# Путь в задании: ASCII-знак перед разделителем каталогов (tools/hw_run.py, src/, ~/x)
# или имя файла с расширением (hw_run.py). Без повторителей в начале: поиск линейный. URL вырезается заранее: ссылка — не файл задания.
TASK_URL = re.compile(r"https?://\S+", re.IGNORECASE)
TASK_PATH_HINT = re.compile(r"[A-Za-z0-9_~.-][/\\]")
TASK_FILE_HINT = re.compile(r"[A-Za-z0-9_-]\.[A-Za-z][A-Za-z0-9]{0,6}\b")


def task_names_no_path(prompt: str) -> bool:
    """True, когда в задании не назван ни один путь к файлу или папке (для предупреждения)."""
    text = TASK_URL.sub(" ", prompt)
    return TASK_PATH_HINT.search(text) is None and TASK_FILE_HINT.search(text) is None


def worker_task_text(prompt: str, task_mode: str) -> str:
    """Задание как его видит исполнитель: у правки — граница ответа. Текст не разбирается:
    в повторе лежит прошлый ответ, слова из него границу не отменяют."""
    if task_mode != "implementation":
        return prompt
    return prompt.rstrip() + "\n\n" + ANSWER_LIMIT_NOTE


def prior_art_problem(prompt: str) -> str | None:
    """None, когда в задании есть раздел «Готовые решения» со ссылкой, с запросами или с причиной."""
    def word(text):
        return re.search(r"[^\W_]", text) is not None
    prompt = prompt.replace("\r\n", "\n")
    pos = 0
    while head := PRIOR_ART_HEAD.search(prompt, pos):  # один проход: разделы не перекрываются
        end = PRIOR_ART_END.search(prompt, head.end())
        pos = end.start() if end else len(prompt)
        body = " ".join(prompt[head.end():pos].split())
        if (PRIOR_ART_LINK.search(body)
                or any(word(m.group(1)) for m in PRIOR_ART_NA.finditer(body))
                or (PRIOR_ART_NONE.search(body) and (query := PRIOR_ART_QUERY.search(body))
                    and word(query.group(1)))):
            return None
    return PRIOR_ART_HELP


def read_council_input(path: str) -> bytes:
    """Байты входа `council record` (#672): '-' — stdin с тем же лимитом, иначе обычный файл
    (read_regular_bytes: без FIFO и симлинков)."""
    limit = hw_scores.COUNCIL_INPUT_LIMIT_BYTES
    if path == "-":
        data = sys.stdin.buffer.read(limit + 1)
        if len(data) > limit:
            raise HwRunError(f"input too big: more than {limit} B")
        return data
    return read_regular_bytes(path, limit)


class HwRunError(Exception):
    """Refusal before anything is launched."""


class TaskOwnerRefused(HwRunError):
    """Отказ «задача/папка заняты»: печатается одна JSON-строка с полем error, код выхода 2.
    Промпт и env в отказ не попадают никогда (значения опций не повторяются)."""

    def __init__(self, payload: dict):
        super().__init__(str(payload.get("error", "занято")))
        self.payload = payload


def _closing_window_order(window):
    return (not window['exhausted'], window['remaining'], window['window'], window['resets_at'] or '')


class QuotaRefused(HwRunError):
    """Explicit live-quota refusal; no silent replacement."""

    def __init__(self, provider, state, hint):
        windows = state['windows']
        self.payload = {'status': 'refused', 'reason': 'limit',
                        'resets_at': state['resets_at'], 'hint': hint,
                        'provider': provider, 'cause': state['cause'],
                        'windows': sorted(windows, key=_closing_window_order)[:LIMIT_WINDOWS_MAX],
                        'windows_total': len(windows),
                        'reserve_percent': live_limits.RESERVE_PERCENT}
        message = limit_refusal_message(self.payload)
        self.payload['message'] = message
        super().__init__(message)


class HermesRefused(HwRunError):
    """Hermes не допущен к запуску: деньги месяца или ключ. Предфильтр замены мог пропустить его
    раньше соседнего задания, поэтому автоматическая замена идёт к следующему кандидату."""


class CleanerUnavailable(HwRunError):
    """The trusted secret cleaner cannot be used for a retry."""


class ClaudeWorkerRefused(HwRunError):
    """Отказ воркера claude (ADR 0004): нет причины последнего резерва или превышена доля.
    Печатается одна JSON-строка с полями ошибки, код выхода 2; промпт и env в отказ не попадают."""

    def __init__(self, payload: dict):
        super().__init__(str(payload.get("error", "отказ")))
        self.payload = payload


# --- roster -> argv ---------------------------------------------------------------------------


def check_identifiers(agent_id: str, effort: str | None) -> None:
    if not SAFE_ID_RE.fullmatch(str(agent_id)):
        raise HwRunError("roster: agent id has characters outside letters, digits and . _ : -")
    if effort and str(effort) not in EFFORT_LEVELS:
        raise HwRunError(f"effort is not one of {EFFORT_LEVELS}")


def _check_hw_run_shape(agent_id: str, entry) -> None:
    """Shape of one roster record: the record, its hw_run block and models are maps, and a model
    spec is a map or empty. A corrupted record refuses with a clear reason (roster.yaml: agent:
    what is wrong) instead of an AttributeError midway into internal_error, code 1."""
    if not isinstance(entry, dict):
        raise HwRunError(f"roster.yaml: {agent_id}: запись не словарь")
    block = entry.get("hw_run")
    if block is None:
        return  # блока нет: обычный маршрут «через hw-run не запускается», не испорченная запись
    if not isinstance(block, dict):
        raise HwRunError(f"roster.yaml: {agent_id}: блок hw_run не словарь")
    quota = block.get('quota')
    if quota is not None and quota not in live_limits.QUOTA_KEYS:
        raise HwRunError('roster: некорректный quota')
    pool = block.get("quota_pool")
    if pool is not None and (not isinstance(pool, str) or not SAFE_ID_RE.fullmatch(pool)):
        raise HwRunError("roster: некорректный quota_pool")
    models = block.get("models")
    if models is not None and not isinstance(models, dict):
        raise HwRunError(f"roster.yaml: {agent_id}: models не словарь")
    for key, spec in (models or {}).items():
        if spec is not None and not isinstance(spec, dict):
            raise HwRunError(f"roster.yaml: {agent_id}: спецификация модели {key} не словарь")


@lru_cache(maxsize=8)
def _yaml_by_text(text: str):
    return yaml.safe_load(text)


def _load_roster(path: Path):
    """roster.yaml с кэшем разбора по содержимому: `hw-run models --all` проверяет сотни пар
    «модель + уровень», и каждая заново разбирала файл (минуты). Ключ — сам текст: правка файла
    сразу даёт новый разбор; копия защищает кэш от изменений вызывающего."""
    return copy.deepcopy(_yaml_by_text(path.read_text(encoding="utf-8")))


def roster_entry(agent_id: str) -> dict:
    path = Path(os.environ.get("HW_RUN_ROSTER", DEFAULT_ROSTER))
    data = _load_roster(path)
    check_identifiers(agent_id, None)
    target = data.get("hw_run_aliases", {}).get(agent_id, agent_id)
    check_identifiers(target, None)
    # a non-dict record cannot match an id: skip it instead of crashing the search; the found
    # record's shape is checked once here, so task and models both refuse instead of crashing
    entry = next((m for m in data["models"] if isinstance(m, dict) and m.get("id") == target), None)
    if entry is None:
        raise HwRunError("roster: unknown agent")
    _check_hw_run_shape(target, entry)
    entry = dict(entry)
    entry["_legacy_name"] = agent_id in data.get("hw_run_aliases", {})
    if target != agent_id:
        entry["_alias_warning"] = f"имя устарело, используй {target}"
    return entry


def _native_token(value, what: str, agent_id: str) -> str:
    """A model id or effort token from the roster, checked before it reaches an argv."""
    if not isinstance(value, str) or not NATIVE_TOKEN_RE.fullmatch(value):
        raise HwRunError(f"roster: {agent_id} hw_run {what} is missing or has unsafe characters")
    return value


def _registry_check(model_id: str, cli: str) -> None:
    registry = model_registry()
    try:
        registry.check(model_id, cli)  # hw-run never passes allow_paid: money stays closed here
    except registry.ModelRefused as exc:
        raise HwRunError(exc.message) from exc
    except registry.RegistryError as exc:
        raise HwRunError(f"model registry unusable: {exc}") from exc


def paid_route_allowed(block) -> bool:
    """Узкий денежный допуск (issue #1124): платный API OpenAI — только программа hermes с
    провайдером openai-api и явной меткой paid_route того же провайдера в ростере. Эти два
    условия держат допуск у записей этой программы; любой другой программе
    платные модели по-прежнему закрыты (запрет реестра cost: paid прежний)."""
    return (isinstance(block, dict) and block.get("cli") == "hermes"
            and block.get("provider") == "openai-api"
            and block.get("paid_route") == "openai-api")


def paid_auto_allowed(block) -> bool:
    """Автоматический подбор и замена тратят деньги только через запись с явной меткой
    paid_auto: true; без неё платный маршрут запускают по имени."""
    return paid_route_allowed(block) and block.get("paid_auto") is True


def _paid_registry_check(model_id: str, cli: str) -> None:
    """Гейт реестра для маршрута с узким допуском: платные записи пускаются (allow_paid),
    остальные ворота (unknown/disabled/runtime) прежние."""
    registry = model_registry()
    try:
        registry.check(model_id, cli, allow_paid=True)
    except registry.ModelRefused as exc:
        raise HwRunError(exc.message) from exc
    except registry.RegistryError as exc:
        raise HwRunError(f"model registry unusable: {exc}") from exc


def _candidate_check(model_id: str, cli: str) -> None:
    """Registry gate for a manual probe candidate: a new version is unknown to the registry —
    that is the reason to probe it; an id the registry does know (an explicit record in
    models.yaml) passes the same gate as an ordinary launch (money, disabled, runtime)."""
    registry = model_registry()
    try:
        known = registry.find(model_id) is not None
    except registry.RegistryError as exc:
        raise HwRunError(f"model registry unusable: {exc}") from exc
    if known:
        _registry_check(model_id, cli)


def probe_plan(agent_id: str, candidate: dict) -> dict:
    """План ручной пробы новой версии (`models --probe --agent X`): обычный план запуска агента
    с рецептом версии-кандидата из очереди проб реестра (pending_probes). Кандидат обязан
    принадлежать семейству и программе агента. Действующий блок квоты этого запаса (hw_limits)
    запуск закрывает, как и обычному заданию."""
    block = roster_entry(agent_id).get("hw_run") or {}
    if (candidate.get("family"), candidate.get("cli")) != (block.get("family"), block.get("cli")):
        raise HwRunError(f"{agent_id}: кандидат пробы не из семейства и программы агента")
    plan = _resolve_plan(agent_id, effort=candidate.get("effort"), recipe=candidate["block"],
                         registry_check=_candidate_check)
    if reason := hw_scores._reviewer_quota_refusal(plan):
        raise HwRunError(reason)
    return plan


def _quota_key(provider: str | None, model_id: str, key: str) -> str:
    """Quota follows the actual Cursor model, including legacy agent overrides."""
    if provider in ("cursor", "openai-api"):
        data = _load_roster(Path(os.environ.get("HW_RUN_ROSTER", DEFAULT_ROSTER)))
        for entry in data["models"]:
            block = (entry.get("hw_run") or {}) if isinstance(entry, dict) else {}
            if block.get("provider") != provider or not block.get("quota_pool"):
                continue
            block = model_registry().family_block(block)
            for name, spec in (block.get("models") or {}).items():
                spec = spec or {}
                ids = [name, spec.get("id", name), *(spec.get("efforts") or {}).values()]
                if model_id in ids:
                    return block["quota_pool"]
    return key


# max и ultra не выбираются сами: только если человек назвал ровно этот уровень (#664).
_PREMIUM_LEVELS = frozenset({"max", "ultra"})


# Ревью без явного --effort идёт на medium (замер 10.12.2026: 5 правок с внесённой ошибкой,
# medium и high нашли одинаково, medium дешевле и быстрее). high — только явно.
REVIEW_DEFAULT_EFFORT = "medium"


def default_effort_level(efforts: dict, *fallbacks: str | None,
                         task_mode: str | None = None) -> tuple[str | None, str | None]:
    """Уровень без явного --effort (#664). Порядок — EFFORT_LEVELS.

    Ревью (task_mode="review"): medium, если он есть. Иначе high, если он есть; иначе
    fallbacks, кроме max и ultra; иначе наибольший уровень из реестра, который не max и
    не ultra. Для набора {low, max, ultra} это low.
    max и ultra без явного запроса не выбираются, даже если уровень единственный.
    (None, None) — выбрать нечего. Функция одна: запуск, подсказка и check_roster_live."""
    if task_mode == "review" and REVIEW_DEFAULT_EFFORT in efforts:
        return REVIEW_DEFAULT_EFFORT, None
    if "high" in efforts:
        return "high", None
    for candidate in fallbacks:
        if candidate and candidate not in _PREMIUM_LEVELS and candidate in efforts:
            return candidate, None
    below = [level for level in EFFORT_LEVELS if level not in _PREMIUM_LEVELS and level in efforts]
    if below:
        return below[-1], None
    return None, None


def effort_choice(named: str | None, reason: str | None, efforts: dict, *fallbacks: str | None,
                  proposed: str | None = None, adopt: bool = False,
                  task_mode: str | None = None) -> dict:
    """Одно решение (уровень, источник, причина) из исходного запроса и итоговой модели.

    named — --effort человека или None. reason — --effort-reason: переносится как есть
    и не заменяется пустым. efforts — уровни итоговой модели. proposed — ступень
    автоповтора. adopt — модель уже другая (подмена, лестница, смена): названный
    уровень, которого у неё нет, заменяется выбором раннера, а не отказом.

    explicit — человек назвал уровень и запуск идёт ровно на нём.
    runner — уровень выбрал раннер. default — умолчание.
    refused — на этой модели этот запрос не запустить (вызывающий отказывает).
    """
    warnings: list[str] = []

    def finish(level: str | None, source: str | None, *, refused: bool = False) -> dict:
        if level in _PREMIUM_LEVELS and source == "explicit" and not reason:
            warnings.append(
                f"явный {level} без причины — решение записано этим предупреждением; "
                "при следующем запуске задай --effort-reason")
        return {"level": level, "source": source if level is not None else None,
                "reason": reason, "warnings": warnings, "refused": refused}

    if proposed is not None and proposed in efforts and (
            proposed not in _PREMIUM_LEVELS or named == proposed):
        return finish(proposed, "explicit" if named == proposed else "runner")
    if named is not None and named in efforts:
        return finish(named, "explicit")
    if named is not None:
        # Модель без уровней не на чем держать запрошенный уровень: прямой запуск
        # отказывает, замена идёт без уровня (как модель, которая уровней не принимает).
        if not efforts:
            return finish(None, None, refused=not adopt)
        if not adopt or named not in EFFORT_LEVELS:
            return finish(None, None, refused=True)
        cap = EFFORT_LEVELS.index(named)
        window = EFFORT_LEVELS[:cap + 1]
        capped = [level for level in window if level in efforts and level not in _PREMIUM_LEVELS]
        blocked = [level for level in window if level in efforts and level in _PREMIUM_LEVELS]
        level = capped[-1] if capped else None
        if level is None:
            level, _note = default_effort_level(efforts, *fallbacks, task_mode=task_mode)
            if level is not None and EFFORT_LEVELS.index(level) > cap:
                level = None
        if level is None:
            return finish(None, None, refused=True)
        if blocked:
            warnings.append(
                f"уровень {named} итоговая модель не держит; max и ultra без явного запроса "
                f"не выбраны, решение: {level}")
        return finish(level, "runner")
    level, _note = default_effort_level(efforts, *fallbacks, task_mode=task_mode)
    return finish(level, "default" if level is not None else None)


def _legacy_slot_account(provider: str | None) -> str | None:
    """Ключ слота для задания старого формата (request.json без поля quota, #679): provider,
    сопоставленный с квотой аккаунта через roster — если у всех исполнителей с этим provider
    одна квота (zai-coding-plan и zai-coding-cn → zcode). Несколько квот, «none» или нечитаемый
    roster — сам provider: счёт по provider, как прежде."""
    if not isinstance(provider, str) or not provider:
        return None
    try:
        data = _yaml_by_text(Path(os.environ.get("HW_RUN_ROSTER", DEFAULT_ROSTER)).read_text(encoding="utf-8"))
        quotas = set()
        for entry in data["models"]:
            block = entry.get("hw_run") if isinstance(entry, dict) else None
            block = block if isinstance(block, dict) else {}
            if (block.get("provider") == provider and isinstance(block.get("quota"), str)
                    and block["quota"] != provider_slots.NO_QUOTA):
                quotas.add(block["quota"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError):
        return provider
    return next(iter(quotas)) if len(quotas) == 1 else provider


def _resolve_plan(agent_id: str, model: str | None = None, effort: str | None = None, *,
                  fast_ok: bool = False, task_mode: str | None = None, recipe: dict | None = None,
                  registry_check=None, effort_reason: str | None = None,
                  proposed: str | None = None, adopt: bool = False,
                  confirmed_only: bool = False,
                  work_kind: str | None = None) -> dict:
    """What would run: program, model id and effort token, all from the roster `hw_run:` block.

    An effort the roster model does not list is a refusal, never a substitution. A model must be in
    the canonical registry (models.yaml), enabled and declared for the program, else it is refused.
    One the registry knows but the roster block does not list runs as the program's own model id
    (the id still has to pass NATIVE_TOKEN_RE, the injection guard), so `--add` needs no code edit. Nothing here touches the filesystem
    beyond reading the roster.

    proposed — ступень, которую раннер просит вместо названного уровня (автоповтор).
    adopt — модель уже не та, что просили (подмена, лестница, смена): уровень считает
    effort_choice, этот путь источник не назначает.

    recipe — already materialized family recipe (default: family_block of the roster block);
    registry_check — the registry gate for the launched ids (default: _registry_check, taken
    at call time). Both are set only by probe_plan: a manual probe of a new version the
    registry does not know yet. confirmed_only — рискованное ревю (объявлены признаки риска):
    никакая версия, поднятая обзором, не запускается — умолчание остаётся по models.yaml
    (PR-4a), а явный итоговый ключ вне рецепта отказывает одной проверкой в конце плана."""
    if registry_check is None:
        registry_check = _registry_check
    check_identifiers(agent_id, effort)
    entry = roster_entry(agent_id)
    agent_id = entry["id"]
    roster_block = block = entry.get("hw_run")
    if not isinstance(block, dict):
        raise HwRunError(f"roster: {agent_id} has no hw_run block")
    cli = block.get("cli")
    if cli not in HW_RUN_CLIS:
        raise HwRunError(f"{agent_id}: no adapter for the roster hw_run cli")
    if paid_route_allowed(roster_block):
        # узкий денежный допуск (issue #1124): только маршруту hermes/openai-api реестр
        # пускает платные записи; всем остальным программам запрет прежний
        registry_check = _paid_registry_check
    if block.get("speed") and not fast_ok:
        raise HwRunError(f"{agent_id}: быстрый режим тратит много токенов; включается только по прямому слову владельца — добавь --fast-ok")
    if recipe is None:
        try:
            block = model_registry().family_block(block, confirmed_only=confirmed_only)
        except model_registry().RegistryError as exc:
            raise HwRunError(f"model registry unusable: {exc}") from exc
    else:
        block = recipe
    models = block.get("models")
    if not isinstance(models, dict) or not models:
        raise HwRunError(f"roster: {agent_id} hw_run has no models")
    key = model if model is not None else block.get("default_model")
    if cli == "opencode2" and isinstance(key, str) and key.endswith(("-fast", "-ultrafast")) and not fast_ok:
        raise HwRunError(f"{agent_id}: быстрый режим тратит много токенов; включается только по прямому слову владельца — добавь --fast-ok")
    warnings: list[str] = []
    if entry.get("_alias_warning"):
        _warn(warnings, entry["_alias_warning"])
    if model is None and block.get("default_model_warning"):
        _warn(warnings, block["default_model_warning"])
    worker_route = task_mode == "implementation" and cli in ROLE_CHECKED_CLIS
    legacy_override = (not worker_route and model is not None and entry.get("_legacy_name") and
                       "legacy_models" in block and key not in block["legacy_models"])
    off_roster = key not in models or legacy_override
    if off_roster and "family" in block and (worker_route or not entry.get("_legacy_name")):
        raise HwRunError(f"{agent_id}: model outside the agent family")
    if off_roster and cli in (model_registry().find(key) or {}).get("route_only_runtimes", []):
        # Маршрут только выделенных записей (напр. Gemini через pi): у старого имени нет своего
        # рецепта этого семейства — запуск и смена идёт через запись-носитель, не off-roster.
        raise HwRunError(f"{agent_id}: model is route-only (route_only_runtimes in models.yaml): "
                         "запуск — только через выделенную запись ростера")
    if off_roster and model is None:
        raise HwRunError(f"roster: {agent_id} hw_run has no valid default_model")
    if off_roster:
        _native_token(key, "model id", agent_id)  # injection guard stays; the value is not echoed
        spec = {}
    else:
        spec = models[key] or {}  # запись проверена по форме при загрузке: словарь или пусто
    # The canonical registry decides whether this model may run at all (unknown, disabled or
    # not declared for this program: refused here, before anything starts).
    canonical = spec.get("id", key) if isinstance(spec.get("id", key), str) else key
    registry_check(canonical, cli)
    if worker_route:
        registry = model_registry()
        try:
            families = registry.family_of_model(canonical)
        except registry.RegistryError as exc:
            raise HwRunError(f"model registry unusable: {exc}") from exc
        entries = _load_roster(Path(os.environ.get("HW_RUN_ROSTER", DEFAULT_ROSTER)))["models"]
        owners = [item for item in entries if isinstance(item, dict)
                  and isinstance(route := item.get("hw_run"), dict)
                  and route.get("cli") == cli and route.get("family") in families]
        # узкий допуск (astra и opus на render) — только умолчанию маршрута, новейшей подключённой
        # модели: владелец назвал «astra 6.3» и «opus latest», прежние версии рисовать не идут
        drawing = _kind_worker(entry, work_kind) and key == block.get("default_model")
        if ((cli == "claude" and "opus" in families and not drawing)
                or (families and "family" in block and block["family"] not in families)
                or (owners and not drawing and not any("worker" in item["can"] for item in owners
                                                       if isinstance(item.get("can"), list)))):
            raise HwRunError(f"{agent_id}: model family does not allow this worker route (ADR 0004)")
    efforts = spec.get("efforts") or {}
    if not isinstance(efforts, dict):
        raise HwRunError(f"roster: {agent_id} hw_run efforts of {key} is not a map")
    # Уровень, источник и причина — одно решение (effort_choice) из исходного запроса
    # и ЭТОЙ модели. Пути выше меняют модель или proposed и зовут план снова.
    human_effort = effort
    choice_named = effort
    if off_roster:
        # No roster levels to check against: a known level goes through as the native token for
        # programs that take it separately; agy and cursor-agent carry it in the model id, which
        # an unlisted model does not have, so the level is dropped with a warning.
        if effort is not None and cli in ("agy", "cursor-agent"):
            _warn(warnings, f"{agent_id}: effort not applied to a model outside the roster")
            choice_named = None
            efforts = {}
        else:
            efforts = {effort: effort} if effort is not None else {}
    mode_default = spec.get("implementation_default_effort") if task_mode == "implementation" else None
    fallbacks = (mode_default, spec.get("default_effort"))
    roster_default = None
    if (effort is None and cli in ("agy", "hermes") and isinstance(spec.get("default_effort"), str)
            and spec["default_effort"] in efforts):
        # agy: roster default_effort beats #664 high, but must not look like explicit --effort;
        # hermes too (issue #1124): a paid API must not fall onto high by default
        roster_default = spec["default_effort"]
    # Ревью с объявленным риском (--review-risk: деньги, прод, данные клиентов, безопасность,
    # канон, крупное) — confirmed_only — без явного уровня остаётся на правиле #664 (high).
    effort_mode = None if confirmed_only else task_mode
    choice = effort_choice(choice_named, effort_reason, efforts, *fallbacks,
                           proposed=proposed, adopt=adopt, task_mode=effort_mode)
    if roster_default is not None and choice["level"] != proposed:
        # принятая ступень автоповтора (proposed) сильнее умолчания ростера — источник остаётся её
        choice = {**choice, "level": roster_default, "source": "default", "refused": False}
    if choice["refused"]:
        if choice_named is not None and not efforts:
            raise HwRunError(f"{agent_id}: model {key} accepts no effort levels; no automatic substitution")
        raise HwRunError(
            f"{agent_id}: effort for {key} is not one of {sorted(efforts)}; no automatic substitution"
        )
    level = choice["level"]
    warnings.extend(choice["warnings"])
    token = _native_token(efforts[level], "effort token", agent_id) if level is not None else None
    base = _native_token(spec.get("id", key), "model id", agent_id)  # off roster: key itself
    provider = block.get("provider")
    if cli == "pi":
        provider = _native_token(provider, "provider", agent_id)
        resolved = base
    elif cli in ("opencode2", "codex", "claude", "hermes"):
        resolved = base  # opencode2: full provider/model, the effort rides on it as `#variant`;
        # codex, claude and hermes: the level is its own flag (-c model_reasoning_effort=… /
        # --effort / --reasoning)
    else:
        # agy and cursor-agent carry the level in the model id itself.
        if efforts and token is None and not off_roster:
            raise HwRunError(f"{agent_id}: model {key} needs an effort, one of {sorted(efforts)}")
        resolved = base if off_roster else (token or base)
    if resolved != canonical:
        registry_check(resolved, cli)  # the id that is actually launched (a level variant)
    if confirmed_only:
        # Рискованное ревью (PR-4a, инвариант 3): итоговый ключ — одной точкой ПОСЛЕ всех
        # разрешений (явный --model, алиас агента, замена при блоке квоты, лестница, смена),
        # а не на каждом входе. Умолчание уже рецепт (family_block с confirmed_only); явный
        # ключ вне рецепта, который реестр знает из обзора, отказывает здесь — подъём обзора
        # не едет на рискованном ревью ни одним путём.
        lifted = model_registry().lift_ids(roster_block)
        if canonical in lifted or resolved in lifted:
            raise HwRunError(f"{agent_id}: рискованное ревью не запускает версию, поднятую обзором "
                             "(PR-4a): умолчание и явный ключ — только рецепт models.yaml")
    if isinstance(provider, str) and "openrouter" in provider.lower():
        raise HwRunError("openrouter запрещён: платный маршрут (деньги, владелец 21.09)")
    found = block.get("discovered") or {}
    # Обнаружена обзором и принята после пробы (models_discovered.json) или рецепт models.yaml.
    # У agy/cursor-agent discovered — только id уровня со своей успешной пробой; уровень без
    # неё идёт по id из models.yaml и остаётся реестровым (возврат Codex, круг 4).
    own = (found.get("levels") or {}).get(level)
    source = ("discovered" if found and key == block["default_model"]
              and (cli not in model_registry().LEVELED_RUNTIMES or own == resolved) else "registry")
    return {
        "agent": agent_id,
        "cli": cli,
        "provider": provider,
        "requested_model": model,
        "model_key": key,
        "model_source": source,
        "quota_key": _quota_key(provider, resolved, key),
        # Модель вне ростера (старое имя агента) не наследует ведро агента (Codex 15.11).
        "quota": live_limits.strict(block.get('quota')) if off_roster else block.get('quota'),
        "resolved_model_id": resolved,
        "requested_effort": level,
        "effort_source": choice["source"],
        "effort_reason": choice["reason"],
        "human_effort": human_effort,
        "effort_reason_in": effort_reason,
        "choice_named": choice_named,
        "effort_proposed": proposed,
        "effort_adopt": adopt,
        "effort_fallbacks": list(fallbacks),
        "native_effort_token": token,
        "efforts": dict(efforts),  # level -> the program's own token, to name what it reported
        "warnings": warnings,
    }


def resolve_plan(agent_id: str, model: str | None = None, effort: str | None = None, *,
                 fast_ok: bool = False, task_mode: str | None = None,
                 effort_reason: str | None = None, proposed: str | None = None,
                 adopt: bool = False, confirmed_only: bool = False,
                 work_kind: str | None = None) -> dict:
    try:
        return _resolve_plan(agent_id, model, effort, fast_ok=fast_ok, task_mode=task_mode,
                             effort_reason=effort_reason, proposed=proposed, adopt=adopt,
                             confirmed_only=confirmed_only, work_kind=work_kind)
    except HwRunError as exc:
        try:
            entry = roster_entry(agent_id)
            # подсказка — те же границы, что у отказа: рискованному ревью показывают только
            # рецепт (confirmed_only), а не поднятые обзором версии
            block = model_registry().family_block(entry.get("hw_run") or {},
                                                  confirmed_only=confirmed_only)
            choices = []
            for key, spec in (block.get("models") or {}).items():
                efforts = (spec or {}).get("efforts") or {}
                levels = list(efforts) if isinstance(efforts, dict) else []
                valid = []
                for level in levels:
                    try:
                        _resolve_plan(agent_id, key, level, confirmed_only=confirmed_only)
                        valid.append(level)
                    except HwRunError:
                        pass
                try:
                    _resolve_plan(agent_id, key, confirmed_only=confirmed_only)
                    usable = True
                except HwRunError:
                    usable = bool(valid)
                if usable:
                    choices.append(f"{key} ({', '.join(valid) if valid else 'без уровней'})")
            hint = '; '.join(choices) or 'нет'
        except (HwRunError, OSError, TypeError, ValueError, model_registry().RegistryError):
            hint = 'нет'
        raise HwRunError(f"{exc}; доступные модели и уровни: {hint}") from exc


def _adopt_plan(agent: str, model: str | None, named: str | None, *,
                effort_reason: str | None = None, task_mode: str | None = None,
                confirmed_only: bool = False) -> dict:
    """План другой модели с тем же исходным запросом. Уровень считает effort_choice."""
    return resolve_plan(agent, model, named, effort_reason=effort_reason,
                        task_mode=task_mode, adopt=True, confirmed_only=confirmed_only)


def _risk_review(review: tuple | None) -> bool:
    """Ревю с признаками риска (ADR 0002): у такого запуска умолчание семейства не едет на
    версию, поднятую обзором, ВООБЩЕ — только рецепт models.yaml (PR-4a; подтверждённые
    подъёмы для рискованного ревью — следующий PR)."""
    return review is not None and bool(review[1])


def _kind_worker(entry: dict, work_kind: str | None) -> bool:
    """worker_kinds записи roster: воркер только на явно названный вид работы."""
    return work_kind is not None and work_kind in (entry.get("worker_kinds") or ())


def check_route_role(agent_id: str, task_mode: str, work_kind: str | None = None) -> None:
    """ADR 0004: маршрут программы codex или claude идёт только с ролью записи roster:
    implementation требует worker, review — reviewer (opus — никогда воркер, astra — никогда
    воркер, luna — никогда проверяющий). Отказ до плана, папки задания и запуска; программы,
    снятые с запрета в этом билете, — только эти две, у остальных поведение не меняется.
    worker_kinds записи — узкий допуск воркером только на названные виды работы (astra-codex и
    opus-claude на render). Подбор auto и suggest его не читает: такой маршрут берут только по имени."""
    entry = roster_entry(agent_id)  # роль всегда у канонической записи, не у имени запроса
    cli = (entry.get("hw_run") or {}).get("cli")
    if cli not in ROLE_CHECKED_CLIS:
        return
    role = "worker" if task_mode == "implementation" else "reviewer"
    can = entry.get("can") if isinstance(entry.get("can"), list) else []
    if role == "worker" and _kind_worker(entry, work_kind):
        return
    if role not in can:
        raise HwRunError(f"{entry['id']}: {cli} в режиме {task_mode} требует роль {role} в roster "
                         f"(can: {', '.join(map(str, can)) or 'не задана'}); ADR 0004")


def _iter_jobs_readonly(scored: set):
    """Снимок заданий вне scores, без восстановления осиротевших и без сигналов процессам."""
    for job in jobs_root().glob("job-*"):
        if job.name in scored:
            continue
        try:
            status = read_json(job / "status.json")
            request = read_json(job / "request.json")
        except (OSError, ValueError):
            continue
        if isinstance(status, dict) and isinstance(request, dict):
            yield job.name, status, request


def claude_worker_records() -> list[dict]:
    """Журнал читается первым: между переходом в terminal и записью scores запуск виден в status."""
    records = hw_scores.read_records()
    scored = {r.get("job_id") for r in records
              if r.get("kind") == "run" and r.get("task_mode") == "implementation"}
    for job_id, status, request in _iter_jobs_readonly(scored):
        if request.get("task_mode") != "implementation":
            continue
        if status.get("state") == "starting":
            continue
        # A pre-launch receipt has no process result; its timestamp belongs to the runner.
        started_at = (None if status.get("reason") == "launch_error" or status.get("rc", 0) is None
                      else status.get("started_at", request.get("started_at")))
        records.append({"kind": "run", "task_mode": "implementation", "job_id": job_id,
                        "agent": status.get("agent", request.get("agent")),
                        "started_at": started_at,
                        "prior_starts": request.get("prior_starts")})
    return records


def check_claude_worker(plan: dict, task_mode: str, reason: str | None) -> dict | None:
    """ADR 0004: воркер claude — последний резерв. Прямой запрос требует непустой
    --claude-worker-reason; автоматическая замена (substituted_from в плане) и есть исчерпание
    резерва, причины не требует. Затем проспективная доля запусков implementation за 7 дней
    (hw_scores.claude_worker_share): превышена — отказ до папки задания и запуска. Действует
    только на программу claude в режиме implementation; остальным планам — None. Словарь доли —
    когда проверка пройдена."""
    if plan["cli"] != "claude" or task_mode != "implementation":
        return None
    if not (reason or "").strip() and not plan.get("substituted_from"):
        raise ClaudeWorkerRefused({
            "status": "refused", "reason": "claude_worker_reason_required",
            "error": f"{plan['agent']}: воркер claude — последний резерв: нужен --claude-worker-reason "
                     "<почему> (ADR 0004)",
            "agent": plan["agent"],
            "hint": "добавь --claude-worker-reason <почему> или запусти другого воркера",
        })
    share = hw_scores.claude_worker_share(claude_worker_records())
    if not share["allowed"]:
        raise ClaudeWorkerRefused({
            "status": "refused", "reason": "claude_worker_share",
            "error": f"{plan['agent']}: {share['refusal']}",
            "agent": plan["agent"],
            "claude_impl_7d": share["claude_impl"], "total_impl_7d": share["total_impl"],
            "projected": share["projected"], "share": share["share"],
            "max_share": hw_scores.CLAUDE_WORKER_MAX_SHARE, "window_days": hw_scores.CLAUDE_WORKER_WINDOW_DAYS,
            "hint": "подожди, пока окно освободится, или запусти другого воркера",
        })
    return share


def _substitute_allowed(agent: str, task_type: str, task_mode: str, entry: dict | None = None,
                        model: str | None = None) -> bool:
    """Допустим ли агент как замена: один набор фильтров для месячной замены и для ступени
    лестницы после premature_finish (отключённый, без нужной роли, платный, быстрый — нет).
    Сам предикат — hw_scores.route_allowed: им отсеивается подсказка (pick_agent_and_effort), а прямой
    запуск (_check_route) берёт из него роль модели. model — запускаемая модель плана: роль читается у
    неё (решение владельца 30.11), без неё — у записи агента."""
    entry = roster_entry(agent) if entry is None else entry
    return hw_scores.route_allowed({"id": agent, **entry}, task_type, task_mode, model)


def _launched_model_cost(agent: str, model: str) -> str | None:
    """Цена запускаемой модели: записи roster, чей рецепт даёт её (как роль, hw_scores.model_roles) —
    дорогая, если дорога хоть одна; записей модели нет — цена неизвестна (None): отказ только по
    известной цене модели, иначе дешёвая модель под дорогим агентом получила бы отказ (ревью 12ff3fbd)."""
    try:
        costs = {entry.get("cost") for entry in hw_scores._model_records(model)}
    except hw_scores.ScoresError:
        costs = set()
    if not costs:
        return None
    return "expensive" if "expensive" in costs else next(iter(sorted(c for c in costs if c) or [None]))


def _check_route(plan: dict, task_type: str, task_mode: str, work_kind: str | None = None) -> None:
    """Роль маршрута прямого запуска (решение владельца 30.11: «ограничения есть на модели — luna
    не может быть проверяющим, astra не рабочей лошадкой»): review — у запускаемой модели роль reviewer,
    implementation — worker (hw_scores.route_role_gap; роль модели — объединение can записей roster,
    чей рецепт даёт её, записи с ролью нет — решает запись агента). Отказ в ревью или на маршруте
    codex/claude (ADR 0004) — до песочницы, папки задания и процесса, в плане и в запуске.
    На остальных маршрутах правка без worker идёт с предупреждением; подсказка и подмена
    (route_allowed) её не предлагают."""
    agent, model = plan["agent"], plan["resolved_model_id"]
    if task_mode == "implementation" and _kind_worker(roster_entry(agent), work_kind):
        return
    # только роль: платное и быстрое прямому запуску уже разрешил реестр (--fast-ok, платно разрешено)
    gap = hw_scores.route_role_gap({"id": agent, **roster_entry(agent)}, task_type, task_mode, model=model)
    if gap is None:
        return
    role, can, reason = gap
    if role == "reviewer" or plan["cli"] in ROLE_CHECKED_CLIS:
        raise HwRunError(f"{agent} с моделью {model} не допущен к режиму {task_mode}: {reason}")
    if _launched_model_cost(agent, model) == "expensive":
        # Владелец 10.12: «вся наша работа по удешевлению идёт прахом» — дорогая модель без роли
        # worker (opus, astra) правку не берёт; дешёвые без роли worker идут с предупреждением (круг 3).
        raise HwRunError(f"{agent} с моделью {model} не допущен к режиму {task_mode}: дорогая модель "
                         f"без роли worker ({reason}); бери следующую модель лестницы: hw-run suggest")
    print(f"hw-run warning: {agent} с моделью {model}: в roster нет роли worker "
          f"(can: {', '.join(sorted(can)) or 'нет'}) — правка идёт, роль решает система оценок", file=sys.stderr)


def launchable_models(agent_id: str) -> set[str]:
    """Все id моделей, которые resolve_plan примет у агента с каким-либо --model/--effort: модели
    его рецепта (ключ, id записи, у agy и cursor-agent — id уровней: тот же список, которым реестр
    объявляет их в _load), а когда рецепт допускает модель вне ростера (у блока нет семейства или
    имя — устаревшее/алиас) — все модели его программы, разрешённые реестром к запуску (выключенные
    и платные — нет). Так считают независимость ревьюера, когда модель автора не названа
    (hw_scores.author_families, ADR 0002). Агент без блока hw_run (запуск строкой launch) — пусто:
    hw-run не знает, с какой моделью он работал."""
    entry = roster_entry(agent_id)
    block = entry.get("hw_run")
    if not isinstance(block, dict) or block.get("cli") not in HW_RUN_CLIS:
        return set()
    cli = block["cli"]
    registry = model_registry()
    try:
        recipe = registry.family_block(block)
        found = set()
        for key, spec in (recipe.get("models") or {}).items():
            found.update(registry.recipe_ids(cli, key, spec))
        if "family" not in block or entry.get("_legacy_name"):
            for mid, record in registry._load().items():  # тот же гейт, что у запуска (registry.check)
                # route_only_runtimes — маршруты выделенных записей (свой рецепт семейства, напр.
                # Gemini через pi на google-ai-ultra): программу CLI по умолчанию не расширяют.
                if (cli in record["runtimes"] and cli not in record.get("route_only_runtimes", [])
                        and record.get("status", "enabled") != "disabled"
                        and not registry.money_refusal(mid, record, runtime=cli)):
                    found.add(mid)
    except registry.RegistryError as exc:
        raise HwRunError(f"model registry unusable: {exc}") from exc
    return found


def _review_author_args(review: tuple) -> tuple[str | tuple[str, ...] | None, bool, tuple | None]:
    """Модель(и) автора, признак смены и записи (агент, модели, смена) всех попыток из объявления ревью."""
    model = review[2] if len(review) > 2 else None
    models = review[3] if len(review) > 3 and review[3] else model
    switched = bool(review[4]) if len(review) > 4 else False
    entries = review[5] if len(review) > 5 and review[5] else None
    return models, switched, entries


def _check_review_plan(agent: str, review: tuple, plan: dict) -> None:
    """Проверка ревьюера для плана запуска (задание, замена, смена модели) по объявлению ревью
    review — (автор, риски, модель автора|None[, все модели, switched, author_entries]).
    Отказ — ScoresError с причиной (значения автора и модели не повторяются)."""
    author_model, author_switched, author_entries = _review_author_args(review)
    hw_scores.check_reviewer(agent, author=review[0], risks=review[1],
                             author_model=author_model, author_switched=author_switched,
                             author_entries=author_entries, plan=plan)


def _review_of_target(
    reviewed_job_id: str, reviews_author: str | None, risks: list[str],
    reviews_author_model: str | None,
) -> tuple[str, list[str], str | None, tuple[str, ...], bool, tuple]:
    """Объявление ревью маршрута --reviews JOB (#671, круги 7–9; ADR 0002) — тот же вид, что у явных
    флагов, плюс полный набор моделей и авторов всех попыток задания (итоговые квитанции, attempt*/,
    switched_from, model_switches, substituted_from) и признак смены для одной проверки
    (hw_scores.check_reviewer). Флаг --reviews объявляет ревю всегда; авторы и все их модели — из
    квитанций проверяемого задания (hw_scores.review_target), риск правки — из квитанции, если он там
    записан, иначе — флага (risks уже проверен). Заданные флаги автора и его модели обязаны совпадать
    с квитанцией (автор и модель — среди авторов/моделей задания): значением флага семейство автора не
    подменить, само значение причина отказа не повторяет. Любая квитанция не читается или противоречит
    себе — отказ (HwRunError), а не тихий пропуск проверки; отказ — до папки задания и запуска."""
    try:
        target = hw_scores.review_target(reviewed_job_id)
        risks = hw_scores.review_risk_gates(target["risks"]) or list(risks)
    except hw_scores.ScoresError as exc:
        raise HwRunError(f"--reviews: {exc}") from exc
    author = reviews_author.strip() if reviews_author is not None else None
    model = reviews_author_model.strip() if reviews_author_model is not None else None
    if author is not None and author not in target["authors"]:
        shown_authors = ", ".join(target["authors"]) if len(target["authors"]) > 1 else target["author"]
        raise HwRunError(f"--reviews-author расходится с автором задания {reviewed_job_id} по его квитанции "
                         f"({shown_authors}): ревьюер проверяется по автору из квитанции (ADR 0002)")
    if model is not None and model not in target["author_models"]:
        shown = (", ".join(target["author_models"])
                 if target.get("switched") or len(target["author_models"]) > 1
                 else target["author_model"])
        raise HwRunError(f"--reviews-author-model расходится с моделью автора в квитанции задания "
                         f"{reviewed_job_id} ({shown}): ревьюер проверяется по модели "
                         "автора из квитанции (ADR 0002)")
    return (target["author"], list(risks), target["author_model"], target["author_models"],
            bool(target.get("switched")), target["author_entries"])


def _review_substitute_ok(plan: dict, review: tuple) -> bool:
    """Проходит ли замена (ступень лестницы, подсказка при живом лимите) ту же проверку ревьюера,
    что и задание, — одной функцией допустимости (hw_scores.reviewer_refusal, ADR 0002): роль по
    фактической модели плана, семейства автора по реестру. Недопустимая — не предлагается."""
    author_model, author_switched, author_entries = _review_author_args(review)
    try:
        return hw_scores.reviewer_refusal(plan["agent"], review[0], review[1], plan=plan,
                                          author_model=author_model, author_switched=author_switched,
                                          author_entries=author_entries) is None
    except hw_scores.ScoresError:
        return False


def _auth_records_now(records: list[dict] | None, now: float | None) -> tuple[list[dict], float]:
    """Журнал и время для отсечения сбоя входа (hw_scores.auth_excluded) у автоматических
    замен: записи переданы сверху — используются; не переданы — журнал читается один раз
    на вызов замены (не на каждого кандидата). Нечитаемое хранилище — пустой журнал:
    замена не выдумывает исключения и не падает (ScoresError и сырой OSError чтения/fstat —
    как у health_page: явный --agent не блокируется сбоем хранилища)."""
    if records is None:
        try:
            records = hw_scores.read_records()
        except (hw_scores.ScoresError, OSError):
            records = []
    return records, (time.time() if now is None else now)


def _fallback_plan(original: dict, task_type: str, task_mode: str, reason: str, quota_snapshot=None,
                   review: tuple | None = None, records: list[dict] | None = None,
                   now: float | None = None) -> dict:
    """Замена при датированном блоке квоты. review — объявление ревью задания (автор, риски, модель
    автора): замена проходит ту же проверку ревьюера, что и сам запуск (подмена правило не обходит),
    неподходящая — пропуск; с признаками риска замена тоже не едет на не проверенную откатом
    поднятую версию (PR-4). Кандидат со свежим сбоем входа (auth) без успешного прогона
    после него пропускается с причиной в limit_skips (hw_scores.auth_excluded — тот же
    факт и те же алиасы, что у подбора; явный --agent не блокируется)."""
    records, now = _auth_records_now(records, now)
    blocks = hw_limits.active()
    quota_snapshot = live_limits.snapshot() if quota_snapshot is None else quota_snapshot
    confirmed_only = _risk_review(review)
    skipped = []
    scoring = hw_scores.load_scoring(warn=hw_scores._warn)
    for name in scoring["fallback"].get(task_type, []):
        agent, _, model = name.partition(":")
        try:
            plan = _adopt_plan(agent, model or None, original.get("human_effort"),
                               effort_reason=original.get("effort_reason_in"), task_mode=task_mode,
                               confirmed_only=confirmed_only)
            if (plan["agent"], plan["model_key"]) == (original["agent"], original["model_key"]):
                continue
            if _monthly_quota_block_reason(plan, blocks):
                continue
            live_reason = live_limits.reason(plan.get('quota'), quota_snapshot)
            if live_reason:
                skipped.append(f'skip {agent}: {live_reason}')
                continue
            if plan["resolved_model_id"].endswith(("-fast", "-ultrafast")):
                continue
            if plan["cli"] == "hermes":
                named = (roster_entry(agent).get("hw_run") or {}).get("replaces")
                if not isinstance(named, list) or original["agent"] not in named:  # строка дала бы поиск подстроки
                    skipped.append(f"skip {agent}: платная замена не для {original['agent']}")
                    continue
                # предфильтр замены (issue #1124): нет цены, потолок месяца, повреждённый
                # журнал или нет ключа — кандидат пропускается с причиной, идёт следующий
                refusal = _hermes_fallback_reason(plan)
                if refusal:
                    skipped.append(f"skip {agent}: {refusal}")
                    continue
        except HwRunError:
            continue  # registry enforces paid/disabled/runtime gates on every candidate
        if hw_scores.auth_excluded(agent, records, now):
            skipped.append(f"skip {agent}: сбой входа (auth) без успешного запуска после него")
            continue
        if hw_scores.catalog_gone(plan["cli"], plan.get("provider"), (plan["resolved_model_id"],), now):
            skipped.append(f"skip {agent}: {hw_scores.CATALOG_GONE}")
            continue
        # тот же предикат, что у прямого запуска итогового плана (_check_route): роль запускаемой модели
        if not _substitute_allowed(agent, task_type, task_mode, model=plan["resolved_model_id"]):
            continue
        if review is not None and not _review_substitute_ok(plan, review):
            continue  # ADR 0002: подмена проходит проверку ревьюера, иначе её и запуск отклонили бы
        plan.update(requested_model=original["requested_model"],
                    substituted_from={"agent": original["agent"], "model": original["model_key"]},
                    substitution_reason=reason, limit_skips=skipped)
        return plan
    raise HwRunError(f"{reason}; нет разрешённой замены для типа {task_type}")


def _next_effort_level(efforts: dict, current: str | None) -> str | None:
    """Ступень выше в efforts той же модели (порядок low < medium < high < xhigh < max из
    EFFORT_LEVELS), только из существующих у модели уровней; нет — None."""
    if current is None or current not in EFFORT_LEVELS:
        return None
    for level in EFFORT_LEVELS[EFFORT_LEVELS.index(current) + 1:]:
        if level in efforts:
            return level
    return None


def _premature_step_up(result: dict) -> str | None:
    """Ступень автоповтора после premature_finish в той же модели, если effort_choice её
    принимает. max и ultra без явного запроса этого уровня не принимаются — ступени нет,
    решает лестница. Нет ступени выше — None."""
    try:
        plan = resolve_plan(result["agent"], result.get("model_key"))
    except (HwRunError, OSError, ValueError):
        return None
    efforts = plan.get("efforts") or {}
    step = _next_effort_level(efforts, result.get("effort"))
    if step is None:
        return None
    choice = effort_choice(result.get("human_effort"), result.get("effort_reason_in"),
                           efforts, proposed=step)
    if choice["level"] != step:
        return None
    try:
        raised = resolve_plan(result["agent"], result.get("model_key"), result.get("human_effort"),
                              effort_reason=result.get("effort_reason_in"), proposed=step)
    except (HwRunError, OSError, ValueError):
        return None
    # у agy и cursor-agent уровень — часть имени модели: его может не быть в каталоге
    gone = hw_scores.catalog_gone(raised["cli"], raised.get("provider"), (raised["resolved_model_id"],), time.time())
    return None if gone else step


def _launch_id(planned):
    """Для подбора: имя модели из плана planned(агент, модель); запуск отказал бы — None."""
    def name(entry: dict, model: str) -> str | None:
        try:
            return planned(str(entry["id"]), model)["resolved_model_id"]
        except HwRunError:
            return None
    return name


def _premature_ladder_plan(result: dict, task_type: str, task_mode: str,
                           review: tuple | None = None, records: list[dict] | None = None,
                           now: float | None = None) -> dict | None:
    """Следующая связка лестницы для типа задачи (механизм suggest: scoring.ladder и
    pick_agent_and_effort из hw_scores, не вторая копия): ступени выше в той же модели нет,
    повтор уходит на связку сразу после текущей модели. Текущей модели нет на лестнице,
    она последняя или кандидаты не проходят реестр/лимиты — None: повтор как сейчас.
    Реестр и лимиты проверяются как у monthly-замены (_fallback_plan). review — объявление ревю
    задания (автор, риски, модель автора): ступень проходит ту же проверку ревьюера, что и запуск
    (_review_substitute_ok); допустимой ступени нет — None («замены нет»), а не недопустимая.
    Связки подбирает pick_agent_and_effort С журналом и временем (records/now): проверки
    auth и FAIL-03 те же, что у подбора — повтор не уходит агенту со свежим сбоем входа
    или отказом confinement; причины отсечения пишутся в stderr, как у живых лимитов."""
    records, now = _auth_records_now(records, now)
    try:
        scoring = hw_scores.load_scoring(warn=lambda *args, **kwargs: None)
        ladder = scoring["ladder"].get(task_type) or []
        if result.get("model_key") not in ladder:
            return None
        tail = ladder[ladder.index(result["model_key"]) + 1:]
        if not tail:
            return None
        data = yaml.safe_load(Path(os.environ.get("HW_RUN_ROSTER", DEFAULT_ROSTER)).read_text(encoding="utf-8")) or {}
        entries = [e for e in model_registry().expand_roster(data).get("models") or []
                   if _substitute_allowed(str(e.get("id")), task_type, task_mode, e)]
        blocks = hw_limits.active()
    except (HwRunError, hw_scores.ScoresError, OSError, TypeError, ValueError,
            model_registry().RegistryError):
        return None

    def planned(agent: str, model: str) -> dict:
        # уровень считает effort_choice из исходного запроса и этой модели
        return _adopt_plan(agent, model, result.get("human_effort"),
                           effort_reason=result.get("effort_reason_in"), task_mode=task_mode,
                           confirmed_only=_risk_review(review))

    for model in tail:
        skips: list[str] = []
        agent, _effort = hw_scores.pick_agent_and_effort(entries, model, task_type, records=records, now=now,
                                                        skips=skips, launch_id=_launch_id(planned))
        for line in skips:
            print(line, file=sys.stderr)  # причины отсечения видны, как у живых лимитов
        if agent is None or (agent, model) == (result.get("agent"), result.get("model_key")):
            continue
        try:
            plan = planned(agent, model)
            if _monthly_quota_block_reason(plan, blocks):
                continue
        except HwRunError:
            continue
        if not _substitute_allowed(agent, task_type, task_mode, model=plan["resolved_model_id"]):
            continue  # роль запускаемой модели — тот же предикат, что у прямого запуска итогового плана
        if review is not None and not _review_substitute_ok(plan, review):
            continue  # ADR 0002: недопустимая правилом ступень не предлагается
        plan.update(requested_model=result.get("requested_model"),
                    substituted_from={"agent": result["agent"], "model": result["model_key"]},
                    substitution_reason="premature_finish")
        return plan
    return None


def _live_plan(plan, task_type, task_mode, data=None, review: tuple | None = None,
               auth_records: list[dict] | None = None, auth_now: float | None = None):
    """План с проверкой живой квоты. На лимите отказ QuotaRefused называет замену из подбора
    (_fallback_plan); review — объявление ревью задания: подбор подсказки проходит ту же проверку
    ревьюера, что и запуск, — предлагаются только допустимые правилом (на prod — не grok)."""
    data = live_limits.snapshot() if data is None else data
    provider = plan.get('quota')
    state = live_limits.assess(provider, data)
    if state['limited']:
        try:
            hint = _fallback_plan(plan, task_type, task_mode, live_limits.reason(provider, data), data,
                                  review=review, records=auth_records, now=auth_now)['agent']
        except HwRunError:
            hint = NO_LIMIT_REPLACEMENT
        raise QuotaRefused(provider, state, hint)
    if not data['available']:
        plan['warnings'].append('limits: unavailable')
    elif state['remaining'] is not None and state['remaining'] < 20:
        plan['warnings'].append(f"limits: {provider} remaining {state['remaining']:.0f}%")
    return plan


def _monthly_quota_block_reason(plan: dict, blocks: dict | None = None) -> str | None:
    """Месячный блок на resolved_model_id или quota_key — как у exact reviewer."""
    blocks = hw_limits.active() if blocks is None else blocks
    # имя модели — лимит подписки; платный API hermes держат потолок и отметки папок ключа
    model = None if plan.get("cli") == "hermes" else plan.get("resolved_model_id")
    for key in (model, plan.get("quota_key")):
        if isinstance(key, str):
            reason = hw_limits.reason(key, blocks)
            if reason:
                return reason
    return None


def _task_plan(agent: str, model, effort, task_type: str, task_mode: str, fast_ok: bool,
               effort_reason: str | None = None, *, proposed: str | None = None,
               adopt: bool = False, review: tuple | None = None,
               auth_records: list[dict] | None = None, auth_now: float | None = None,
               work_kind: str | None = None) -> dict:
    """План запуска с месячной заменой при блоке квоты; review — объявление ревью задания
    (автор, риски, модель автора), если о ревью заявлено: замена обязана пройти проверку ревьюера (ADR 0002).
    Ревю с признаками риска не запускает поднятую обзором версию до её проверки откатом (PR-4)."""
    check_identifiers(agent, effort)
    confirmed_only = _risk_review(review)
    try:
        original = resolve_plan(agent, model, effort, fast_ok=fast_ok, task_mode=task_mode,
                                effort_reason=effort_reason, proposed=proposed, adopt=adopt,
                                confirmed_only=confirmed_only, work_kind=work_kind)
    except HwRunError as requested_error:
        # Запрошенный уровень эта модель не держит. Если она ещё и в лимите, нужен
        # хоть какой-то план, чтобы узнать ведро; уровень замены посчитает fallback
        # из исходного запроса, а не из потолка «ultra».
        try:
            original = resolve_plan(agent, model, None, fast_ok=fast_ok, task_mode=task_mode,
                                    effort_reason=effort_reason, confirmed_only=confirmed_only,
                                    work_kind=work_kind)
        except HwRunError:
            raise requested_error
        original["human_effort"] = effort
        original["effort_reason_in"] = effort_reason
        if _monthly_quota_block_reason(original) is None:
            raise requested_error
    _live_plan(original, task_type, task_mode, review=review, auth_records=auth_records, auth_now=auth_now)
    reason = _monthly_quota_block_reason(original)
    if reason is None:
        return original
    replacement = _fallback_plan(original, task_type, task_mode, reason, review=review,
                                 records=auth_records, now=auth_now)
    return _live_plan(replacement, task_type, task_mode, review=review,
                      auth_records=auth_records, auth_now=auth_now)


def available_models(agent_id: str | None = None, *, all_models: bool = False) -> list[dict]:
    blocks = hw_limits.active()
    registry = model_registry()
    try:
        catalog = registry._load()
    except registry.RegistryError as exc:
        raise HwRunError(f"model registry unusable: {exc}") from exc
    path = Path(os.environ.get("HW_RUN_ROSTER", DEFAULT_ROSTER))
    roster = _load_roster(path)
    entries = roster["models"]
    aliases = roster.get("hw_run_aliases") or {}
    if agent_id:
        entries = [roster_entry(agent_id)]
    rows = []
    for entry in entries:
        agent = (entry.get("id") or "?") if isinstance(entry, dict) else "?"
        try:
            _check_hw_run_shape(str(agent), entry)
        except HwRunError as exc:
            # испорченная запись: строка-причина для этого агента, остальные агенты выводятся
            detail = str(exc).split(": ", 2)[-1]
            rows.append({'agent': agent, 'model': None, 'cli': None, 'enabled': False,
                         'declared': False, 'in_roster': False, 'paid': False, 'efforts': [],
                         'provider': None, 'status': f'недоступна: испорченная запись: {detail}',
                         'available': False,
                         'reason': f'недоступна: испорченная запись: {detail}'})
            continue
        block = entry.get("hw_run")
        if not isinstance(block, dict):
            if not (all_models or agent_id) and agent in aliases:
                continue  # старое имя с заменой в hw-run: в коротком списке строка замены; видно с --all или --agent
            rows.append({'agent': entry['id'], 'model': None, 'cli': None, 'enabled': False,
                         'declared': False, 'in_roster': False, 'paid': False, 'efforts': [],
                         'provider': None, 'status': 'недоступна: нет блока hw_run',
                         'available': False, 'reason': 'через hw-run не запускается: нет блока hw_run'})
            continue
        if block.get("cli") not in HW_RUN_CLIS:
            continue
        cli = block['cli']
        try:
            block = registry.family_block(block)  # `family:` раскрывается в модели семейства, как при запуске
        except registry.RegistryError as exc:
            rows.append({'agent': agent, 'model': None, 'cli': cli, 'enabled': False,
                         'declared': False, 'in_roster': False, 'paid': False, 'efforts': [],
                         'provider': block.get('provider'), 'status': f'недоступна: {exc}',
                         'available': False, 'reason': f'model registry unusable: {exc}'})
            continue
        roster_models = block.get('models') or {}
        default_key = block.get('default_model')
        # откуда модель по умолчанию: из обзора после пробы (обнаружена+проба) или рецепт models.yaml
        lifted = bool(block.get('discovered'))
        keys = set(roster_models) | (set(catalog) if all_models else set())
        for key in sorted(keys):
            spec = roster_models.get(key) or {}
            canonical = spec.get('id', key)
            record = catalog.get(canonical)
            enabled = bool(record and record.get('status', 'enabled') == 'enabled')
            declared = bool(record and cli in record.get('runtimes', []))
            paid = bool(registry.money_refusal(canonical, record, runtime=cli))
            levels = []
            reason = None
            try:  # узкий допуск hermes/openai-api: гейт тот же, что у запуска (issue #1124)
                (_paid_registry_check if paid_route_allowed(block) else _registry_check)(canonical, cli)
            except HwRunError as exc:
                reason = str(exc)
            if reason is None:
                candidates = spec.get('efforts') or {}
                if key not in roster_models and cli in ('pi', 'opencode2'):
                    candidates = EFFORT_LEVELS
                for level in candidates:
                    try:
                        _resolve_plan(agent, key, level)
                        levels.append(level)
                    except HwRunError:
                        pass
                try:
                    _resolve_plan(agent, key)
                except HwRunError as exc:
                    if not levels:
                        reason = str(exc)
            if reason is not None:
                reason = reason.split('. Добавить: ', 1)[0].split('. Включить: ', 1)[0]
                if paid:
                    reason += '; платный маршрут, нужен явный выбор владельца'
            in_roster = key in roster_models
            if not in_roster and reason is not None:
                continue
            provider = block.get('provider')
            quota_reason = hw_limits.reason(_quota_key(provider, canonical, key), blocks)
            reason = quota_reason or reason or (_hermes_money_reason(canonical) if cli == "hermes" else None)
            status = f'недоступна: {reason}' if reason else 'доступна'
            if not in_roster and not reason:
                status = (f'вне списка агента: принимается по runtime {cli}; '
                          f'провайдер агента {provider or "не указан"} — совместимость не проверена')
            source = ("discovered" if lifted else "registry") if key == default_key else None
            rows.append({'agent': agent, 'model': key, 'cli': cli, 'enabled': enabled,
                         'declared': declared, 'in_roster': in_roster, 'paid': paid,
                         'provider': provider, 'status': status, 'source': source,
                         'efforts': levels, 'available': reason is None, 'reason': reason})
    return rows


def _launched_ids() -> dict[str, set[str]]:
    """id каталога, которые рецепты агентов уже запускают, по программам (у pi — с провайдером):
    всё остальное из каталога — «найдено, не подключено» в hw-run models."""
    registry = model_registry()
    used: dict[str, set[str]] = {}
    roster = _load_roster(Path(os.environ.get("HW_RUN_ROSTER", DEFAULT_ROSTER)))
    for entry in roster["models"]:
        block = entry.get("hw_run") if isinstance(entry, dict) else None
        if not isinstance(block, dict) or block.get("cli") not in HW_RUN_CLIS:
            continue
        try:
            block = registry.family_block(block)
        except registry.RegistryError:
            continue  # испорченный рецепт: строка агента в available_models уже называет причину
        cli, provider = block["cli"], block.get("provider")
        models = block.get("models")
        for key, spec in (models.items() if isinstance(models, dict) else ()):
            spec = spec if isinstance(spec, dict) else {}
            efforts = spec.get("efforts")
            tokens = (efforts.values() if isinstance(efforts, dict) else ())
            for mid in filter(lambda item: isinstance(item, str), {key, spec.get("id", key), *tokens}):
                used.setdefault(cli, set()).add(provider + "/" + mid if cli == "pi" and provider else mid)
    return used


def _models_discovery(agent_id, log):
    """Блок обзора моделей для `hw-run models`: (словарь для --json, строки для текста)."""
    import models_discovered

    registry = model_registry()
    state, note = registry.discovered()
    used = {} if state is None else _launched_ids()  # найденное, что уже запускают рецепты, не показывается
    return models_discovered.block(state, note, used, log, agent_id=agent_id)


# What limits a task, recorded in request.json, result.json and the acceptance receipt.
REVIEW_CONFINEMENT = "bwrap_read_only"
FULL_ACCESS = "full_access_bypass_flags"
# The only words an ordinary confinement refusal writes into the scores store: no paths and no
# probe output (that tail can hold environment values) reach a shared record.
REVIEW_REFUSAL_REASON = "review refused (confinement: refused)"

# Review sees: system folders read-only, an EMPTY writable HOME (tmpfs) with only what a program needs
# to start bound into it, the work folder read-only. Nothing else of the host is there.
SYSTEM_RO = ("/usr", "/etc", "/opt", "/bin", "/sbin", "/lib", "/lib64")  # a symlink is recreated as one
HOME_RO = (".local/bin", ".local/opt", ".local/lib", ".local/share/cursor-agent",
           ".local/share/uv")  # toolchains and the program itself; .local/share/uv is the target of
# the ~/.local/bin tool symlinks (graphify, graphify-mcp: uv tool "graphifyy"), so without it the
# review sees the symlink but the binary behind it is dangling (gbrain-gf-mcp lesson)
# Probes never inherit runtime settings, history or services. Only these native login files can
# be bound from the host, individually and read-only; unsupported login layouts fail closed.
PROBE_AUTH = {
    "pi": (".pi/agent/auth.json",),
    "agy": (".gemini/oauth_creds.json",),
    "codex": (".codex/auth.json",),
    "claude": (".claude/.credentials.json",),
    "cursor-agent": (".cursor/auth.json",),
    "opencode2": (".local/share/opencode/auth.json",),
}
# The program's own settings, cache and sessions (relative to HOME): an overlay, writes go to a layer
# in the job folder that is deleted afterwards; the originals stay untouched. Auth files stay readable.
SERVICE_DIRS = {
    "pi": (".pi",),
    "cursor-agent": (".cursor", ".config/cursor"),
    "agy": (".gemini",),
    "codex": (".codex",),
    "claude": (".claude",),
    # opencode2 (owner 30.11): config, data (auth, the session store) and the model cache. Its state
    # folder (~/.local/state/opencode: the background service endpoint, prompt history) is not bound.
    "opencode2": (".config/opencode", ".local/share/opencode", ".cache/opencode"),
}
# Plugins help a program write code (agy: ponytail). A review does not need them: inside the program's
# folder these get an empty folder instead, and the MCP scan does not walk them. Code tasks keep them.
# opencode2: its plugins (the Jev plugin is a link outside the sandbox) and the history of every other
# session (file snapshots, diffs, tool output, shell snapshots, logs); a review starts without them.
REVIEW_HIDDEN = {
    "agy": (".gemini/config/plugins",),
    "opencode2": (".config/opencode/plugin", ".config/opencode/plugins",
                  ".local/share/opencode/snapshot", ".local/share/opencode/storage",
                  ".local/share/opencode/tool-output", ".local/share/opencode/shell",
                  ".local/share/opencode/log"),
}
# Files a review starts empty in its overlay layer. opencode2 keeps every session of every project in
# one sqlite file per user (1.9 GB live, written by the background service while a review would copy
# it up): the review creates its own (an empty file is a new database and an empty WAL). The MCP token
# store is an empty object: a review runs without MCP. The service password (~/.config/opencode/
# service.json) is an empty object too: `--standalone` needs no background service, so a review has
# no password to read and print (review 30.11, круг 2).
REVIEW_FRESH = {
    "opencode2": {".local/share/opencode": {"opencode.db": "", "opencode.db-wal": "", "opencode.db-shm": "",
                                            "mcp-auth.json": "{}"},
                  ".config/opencode": {"service.json": "{}"}},
    # Headless read-only codex review must not run host interactive hooks (~/.codex/hooks.json)
    # whose scripts live outside the bwrap sandbox (missing script -> exit 2 -> empty turn).
    "codex": {".codex": {"hooks.json": '{"hooks": {}}\n'}},
}
# MCP in review: every MCP declaration is scrubbed from the program's settings (overlay copies) and
# from the project, except these local stdio servers, by name AND command (they start inside the
# sandbox and are limited by it). See scrub_mcp.
MCP_ALLOW = {"codegraph": "codegraph", "serena": "uvx", "graphify": "graphify-mcp"}
# The only keys an allowlisted server keeps: the command was checked on the review's own PATH, so
# a kept `env` (PATH), `cwd` or `envFile` would point the start somewhere else (SEC-09).
MCP_SERVER_KEYS = frozenset({"command", "args", "type", "disabled"})
# serena is pulled by uvx --from pinned to one exact upstream commit; any other --from value
# (a branch, a tag, a foreign URL) would fetch and run someone else's package in the review
SERENA_FROM_RE = re.compile(r"git\+https://github\.com/oraios/serena@[0-9a-f]{40}")
# opencode reads `opencode.json(c)` in every folder from the farthest ancestor down to the work folder,
# then the same chain under `.opencode/`.
PROJECT_MCP_FILES = (".mcp.json", ".cursor/mcp.json", ".pi/mcp.json", ".gemini/settings.json",
                     "opencode.json", "opencode.jsonc", ".opencode/opencode.json", ".opencode/opencode.jsonc")
PROJECT_MCP_DIRS = frozenset(rel.split("/")[0] for rel in PROJECT_MCP_FILES if "/" in rel)
# Files each program itself loads MCP servers from: the field mcp_servers_configured counts only
# these (a config the program never reads must not promise a server). The pi 1.7.0 loader reads
# exactly the home one under HOME and the project one in its working folder only (never in the
# git root above it) and only for a trusted project (pi-mcp-config.js:106); hw-run launches pi
# with --approve (pi cli/args.js:266: projectTrustOverride = true, core/project-trust.js:19
# returns the override at once), so every hw-run launch trusts the project. Programs absent
# from the table have no described load list — their field stays None.
MCP_LOAD_FILES = {"pi": {"home": (".pi/agent/mcp.json",), "project": (".pi/mcp.json",)}}
# Правила загрузчика pi 1.7.0 (#703), по которым поле разбирает его файлы.
_MCP_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")  # pi-mcp config.js:18 SERVER_NAME
MCP_SCAN_DEPTH, MCP_SCAN_MAX = 3, 2_000_000  # settings are small, nested a little; sessions and chats are skipped
NOT_CONFIG = (".md", ".txt", ".log")  # a symlink with such a name AND target is not read as settings
MCP_SCAN_SKIP = {"sessions", "chats", "projects", "logs", "cache", "node_modules", "skills", "extensions", "conversations"}
# The only environment variables a review gets (by name; values are copied, never printed).
ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME", "SHELL")
# Implementation runs unwrapped, but its environment is a whitelist too (owner 19.11.2026): the review
# list plus what builds and tests need (home, temp, XDG folders, the user's systemd bus, caches,
# proxies and CA files). Session tokens, keys, ssh/git askpass, Orca and Claude variables stay out.
# Files on disk stay readable — this narrows the environment only (docs/HW_RUN_SECURITY.md).
WORKER_ENV_ALLOW = ENV_ALLOW + (
    "HOME", "TMPDIR", "TZ", "LANGUAGE", "COLORTERM", "NO_COLOR",
    "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
    "DBUS_SESSION_BUS_ADDRESS", "PIP_CACHE_DIR", "UV_CACHE_DIR", "COREPACK_ENABLE_AUTO_PIN",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
)
# No access to the host through the network: pasta gives a private network with internet but no
# route to the host's loopback or gateway, nothing is forwarded in. pasta still reaches the host's other
# addresses (docker bridges, private ranges), so these are blackholed with `ip route` before bwrap
# starts; bwrap's own user namespace has no CAP_NET_ADMIN over this network and cannot remove them.
PASTA_ARGS = ("--config-net", "--no-map-gw", "-t", "none", "-u", "none", "-T", "none", "-U", "none", "--quiet")
BLOCKED_V4 = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10")
BLOCKED_V6 = ("fc00::/7", "fe80::/10")


def _host_addresses() -> list[str]:
    """Non-loopback addresses of this host (`ip -o addr`), to be unreachable from the review.
    A missing, failing or timed-out `ip` refuses the review: an empty list would silently
    leave the host's public addresses reachable (fail closed)."""
    try:
        out = subprocess.run(["ip", "-o", "addr"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HwRunError(f"review refused (confinement: refused): cannot list host addresses ({type(exc).__name__})") from exc
    if out.returncode != 0:
        raise HwRunError(f"review refused (confinement: refused): cannot list host addresses (ip rc {out.returncode})")
    found = []
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) > 3 and parts[2] in ("inet", "inet6") and not parts[3].startswith(("127.", "::1/")):
            found.append(parts[3].split("/")[0])
    return sorted(set(found))


NET_SCRIPT = r"""
import ipaddress, json, os, subprocess, sys
V4, V6, HOST = json.loads(sys.argv[1])
def ip(fam, *a):
    return subprocess.run(["ip", fam, *a], capture_output=True, text=True)
def routes(fam):
    shown = ip("-j", fam, "route", "show")
    if shown.returncode:
        sys.exit(97)
    return json.loads(shown.stdout or "[]")
for fam, blocks in (("-4", V4), ("-6", V6)):
    nets = [ipaddress.ip_network(b) for b in blocks]
    for b in blocks:  # every copied host route into the range, whatever its device, metric or count
        ip(fam, "route", "flush", "root", b)
    for b in blocks:
        if ip(fam, "route", "add", "blackhole", b).returncode:
            sys.exit(97)
    for r in routes(fam):  # check after: nothing but our blackholes may overlap a blocked range
        if r.get("type") != "blackhole" and r.get("dst") != "default" and any(
                ipaddress.ip_network(r["dst"], strict=False).overlaps(n) for n in nets):
            sys.exit(97)
for addr in HOST:  # the local copy of pasta's own address wins over this
    fam, host = ("-6", addr + "/128") if ":" in addr else ("-4", addr + "/32")
    if ip(fam, "route", "flush", "root", host).returncode or ip(fam, "route", "add", "blackhole", host).returncode:
        sys.exit(97)
os.execvp(sys.argv[2], sys.argv[2:])
"""


PASTA_NNP_SCRIPT = r'''
"""Private network setup under NoNewPrivileges, invoked by hw_run via python -I -c.

The packaged pasta AppArmor profile uses Ux for commands, which NoNewPrivileges
forbids. Use pasta's existing-namespace mode. The launching PID stays the same
through unshare, the route guard and bwrap; the attach helper receives no job FDs.
"""
import os, sys

# Running inside unshare. Only signal readiness after verifying both namespaces.
# pasta's initial process returns success after configuring the interface. Its
# daemon watches this PID's namespace and exits when that namespace goes away.
INSIDE = """
import os, select, signal, sys
helper, ready, user, net = sys.argv[1:5]
if os.readlink('/proc/self/ns/user') == user or os.readlink('/proc/self/ns/net') == net:
    sys.exit(97)
pidfd = os.pidfd_open(int(helper))
os.write(int(ready), b'1')
os.close(int(ready))
events = select.poll()
events.register(pidfd, select.POLLIN)
if not events.poll(15000):
    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
    os.waitpid(int(helper), 0)
    sys.exit(97)
_, status = os.waitpid(int(helper), 0)
os.close(pidfd)
if status:
    sys.exit(os.waitstatus_to_exitcode(status) if os.WIFEXITED(status) else 97)
os.execv(sys.argv[5], sys.argv[5:])
"""


def main():
    split = sys.argv.index("--")
    pasta, guarded = sys.argv[1:split], sys.argv[split + 1:]
    user, net = (os.readlink("/proc/self/ns/" + ns) for ns in ("user", "net"))
    target = os.getpid()
    read, ready = os.pipe()
    helper = os.fork()
    if not helper:
        import ctypes, signal
        os.close(ready)
        # Bind the short-lived attach process to the launching thread, including
        # cancellation before pasta starts. The daemon monitors the namespace.
        if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != target:
            os._exit(97)
        if os.read(read, 1) != b"1":
            os._exit(97)
        os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
        os.closerange(3, os.sysconf("SC_OPEN_MAX"))
        os.execvpe(pasta[0], [*pasta, str(target)], {})
    os.close(read)
    os.set_inheritable(ready, True)
    os.execve("/usr/bin/unshare", [
        "/usr/bin/unshare", "-Urn", "/usr/bin/python3", "-I", "-c", INSIDE,
        str(helper), str(ready), user, net, *guarded,
    ], {})


main()
'''
PASTA_NNP_PREFIX = ("/usr/bin/python3", "-I", "-c", PASTA_NNP_SCRIPT)


def _no_new_privs() -> bool:
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii", errors="replace").splitlines():
            if line.startswith("NoNewPrivs:"):
                value = line.partition(":")[2].strip()
                if value in ("0", "1"):
                    return value == "1"
    except OSError:
        pass
    raise HwRunError("review refused (confinement: refused): cannot read NoNewPrivs")


def _net_wrap(pasta: str, inner: list[str]) -> list[str]:
    """pasta, then (inside its network) the removal of copied host routes into private ranges and the
    route blackholes, then `inner` (bwrap ...)."""
    spec = json.dumps([list(BLOCKED_V4), list(BLOCKED_V6), _host_addresses()])
    prefix = PASTA_NNP_PREFIX if _no_new_privs() else ()
    return [*prefix, pasta, *PASTA_ARGS, "--", "/usr/bin/python3", "-I", "-c", NET_SCRIPT, spec, *inner]


_CI_HOST_CLASS = Path("/etc/hw-ci/host-class")
_RESOLV_CONF = Path("/etc/resolv.conf")
_RESOLVED_STUB = Path("/run/systemd/resolve/stub-resolv.conf")
_RESOLVED_UPSTREAM = Path("/run/systemd/resolve/resolv.conf")


def _dedicated_ci() -> bool:
    try:
        fd = os.open(_CI_HOST_CLASS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            return (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
                    and info.st_size <= 4096 and b"HW_CI_HOST_CLASS=dedicated-hw-ci" in f.read(4097).splitlines())
    except OSError:
        return False


def _ci_dns_bind(job: Path) -> list[str]:
    """The host stub is unreachable across netns. Keep /run private and expose
    only resolved's public upstream addresses, never its sockets or search list.
    If no safe upstream is available, retain the isolated, offline configuration.
    """
    if not _dedicated_ci() or not _no_new_privs():
        return []
    try:
        if not _RESOLV_CONF.is_symlink() or _RESOLV_CONF.resolve(strict=True) != _RESOLVED_STUB:
            return []
        directory = _RESOLVED_UPSTREAM.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o022:
            return []
        fd = os.open(_RESOLVED_UPSTREAM, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, directory.st_uid)
                    or info.st_mode & 0o022 or info.st_size > 65536):
                return []
            data = f.read(65537)
        if len(data) > 65536:
            return []
        servers = []
        for line in data.decode("ascii").splitlines():
            fields = line.partition("#")[0].split()
            if fields[:1] != ["nameserver"]:
                continue
            if len(fields) != 2 or "%" in fields[1]:
                return []
            ip = ipaddress.ip_address(fields[1])
            if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified
                    or (ip.version == 6 and ip.is_site_local)):
                return []
            servers.append(f"nameserver {ip}\n")
        if not servers:
            return []
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=job,
                                         prefix="resolv-", delete=False) as out:
            out.writelines(servers)
        return ["--ro-bind", out.name, str(_RESOLVED_STUB)]
    except (OSError, ValueError, RuntimeError):
        return []


def _system_mounts() -> list[str]:
    args: list[str] = []
    for path in map(Path, SYSTEM_RO):
        if path.is_symlink():
            args += ["--symlink", os.readlink(path), str(path)]
        elif path.exists():
            args += ["--ro-bind", str(path), str(path)]
    return args


def require_sandbox() -> tuple[str, str]:
    """(pasta, bwrap) that really start here; review is refused otherwise, never run unsandboxed."""
    found = {name: shutil.which(name) for name in ("pasta", "bwrap")}
    for name, path in found.items():
        if path is None:
            raise HwRunError(f"review refused (confinement: refused): {name} not found; no unsandboxed review")
    pasta, bwrap = found["pasta"], found["bwrap"]
    inner = [bwrap, *_system_mounts(), "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "/usr/bin/true"]
    try:
        probe = subprocess.run(
            _net_wrap(pasta, inner),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=PROOF_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HwRunError(f"review refused (confinement: refused): sandbox probe failed: {type(exc).__name__}") from exc
    if probe.returncode != 0:
        tail = probe.stderr.decode("utf-8", "replace").strip()[-120:]
        raise HwRunError(f"review refused (confinement: refused): sandbox probe rc {probe.returncode}: {tail}")
    return pasta, bwrap


def _git_dirs(cwd: Path) -> tuple[Path, Path | None]:
    """(the repo top folder or cwd, the git common dir when it lies outside it: a worktree)."""
    def ask(*what: str) -> Path | None:
        try:
            out = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", *what],
                                 capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None

    top = ask("--show-toplevel") or cwd
    common = ask("--git-common-dir")
    return top, (common if common is not None and not common.is_relative_to(top) else None)


# keys that stay in a git config copy (everything else, includes and credentials above all, is dropped)
GIT_KEEP_CORE_DROP = {"sshcommand", "askpass", "fsmonitor", "hookspath", "gitproxy", "editor", "pager", "excludesfile",
                      "attributesfile", "alternaterefscommand"}
GIT_KEEP_REMOTE = {"url", "pushurl", "fetch", "push", "tagopt", "prune"}
GIT_KEEP_SUBMODULE = {"url", "path", "branch", "active", "ignore", "fetchrecursesubmodules"}


def _git_keep(key: str) -> bool:
    parts = key.split(".")
    if parts[0] in ("core", "extensions"):
        return parts[0] == "extensions" or parts[-1] not in GIT_KEEP_CORE_DROP
    if parts[0] == "branch":
        return True
    if parts[0] in ("remote", "submodule") and len(parts) >= 3:
        return parts[-1] in (GIT_KEEP_REMOTE if parts[0] == "remote" else GIT_KEEP_SUBMODULE)
    return False


def strip_userinfo(value: str) -> str:
    """A remote URL without the login or token. The last `@` ends the userinfo (a password may hold `/`,
    `@` and `?`, which `urllib` would split wrongly); in `scheme://` form the prefix is dropped when it has
    a `:` (user:password) or no `/`; scp form `user@host:path` loses `user@` only when `user` has a `:`."""
    if "@" not in value:
        return value
    if "://" in value:
        scheme, rest = value.split("://", 1)
        prefix, host = rest.rsplit("@", 1)
        return f"{scheme}://{host}" if ":" in prefix or "/" not in prefix else value
    prefix, host = value.rsplit("@", 1)
    return host if ":" in prefix else value


def _git_list(path: Path) -> list[tuple[str, str]]:
    """Entries of one git config file as git parses them (`--null`, includes not followed)."""
    out = subprocess.run(["git", "config", "--file", str(path), "--list", "--null"], capture_output=True,
                         timeout=10, stdin=subprocess.DEVNULL, check=False)
    if out.returncode != 0:
        raise ValueError(path)
    pairs = (entry.partition("\n") for entry in out.stdout.decode("utf-8", "replace").split("\0"))
    return [(k.strip(), v) for k, _, v in pairs if k.strip()]


def git_includes(path: Path, bound: list[Path]) -> list[Path]:
    """Files to empty: every file reached through include / includeIf from `path`, recursively and
    through files outside the bound folders too (a visited set stops loops), that lies inside the bound
    folders. A file git cannot parse is not followed."""
    roots = [f.resolve() for f in bound]
    visited = {path.resolve()}
    todo, found = [path], []
    while todo:
        here = todo.pop()
        try:
            entries = _git_list(here)
        except (ValueError, OSError, subprocess.SubprocessError):
            continue
        for key, value in entries:
            if (key.startswith("include.") or key.startswith("includeif.")) and key.endswith(".path") and value:
                inc = (here.parent / Path(value).expanduser()).resolve()
                if inc in visited or not inc.is_file():
                    continue
                visited.add(inc)
                todo.append(inc)
                if any(inc.is_relative_to(r) for r in roots):
                    found.append(inc)
    return found


def scrub_git_config(source: Path, target: Path) -> None:
    """Rebuild a git config from git's own parser (`git config --file --list --null`, includes not
    followed) keeping only a whitelist of keys; URLs lose their login or token. A symlink or a file the
    parser rejects refuses the review. """
    if source.is_symlink():
        raise HwRunError(f"review refused (confinement: refused): git config {source} is a symlink")
    try:
        entries = _git_list(source)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise HwRunError(f"review refused (confinement: refused): git config {source} is not readable by git") from exc
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    for key, value in entries:
        if _git_keep(key):
            subprocess.run(["git", "config", "--file", str(target), "--add", key, strip_userinfo(value)],
                           check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=10)
    if not target.exists():
        target.touch()
    target.chmod(0o600)


def _git_configs(top: Path, common: Path | None):
    """Config files of the bound git dirs: `config`, `config.worktree`, those of linked worktrees and of
    submodules (`modules/**`). A symlink is kept in the list so that scrubbing refuses it."""
    gits = [g for g in (top / ".git" if (top / ".git").is_dir() else None, common) if g is not None]
    for here, dirs, _files in os.walk(top):  # clones inside the tree (vendor/x/.git) are bound with it
        if ".git" in dirs:
            dirs.remove(".git")
            if Path(here) != top:
                gits.append(Path(here) / ".git")
    seen = []
    for git in gits:
        seen += [git / "config", git / "config.worktree", *sorted(git.glob("worktrees/*/config.worktree"))]
        for here, dirs, files in os.walk(git / "modules"):
            dirs[:] = [d for d in dirs if d != "objects"]
            seen += [Path(here) / n for n in files if n in ("config", "config.worktree")]
    return [f for f in dict.fromkeys(seen) if f.is_symlink() or f.is_file()]


def refuse_unsafe_workdir(top: Path, common: Path | None, cwd: Path) -> None:
    """The bound folders must not be HOME, hold HOME, or hold the job store: the tmpfs home would
    be undone by the read-only bind and the reviewer would see every secret folder and every job."""
    home, jobs = Path.home().resolve(), jobs_root().resolve()
    for folder in (top, common, cwd):
        if folder is None:
            continue
        real = folder.resolve()
        if real == home or home.is_relative_to(real) or real == jobs or jobs.is_relative_to(real):
            raise HwRunError(f"review refused (confinement: refused): work folder {folder} is or contains the home folder "
                             "or the job store; run the review from a project folder")


_SYSTEM_CACHE: dict[Path, tuple[list[Path], list[Path]]] = {}  # system folders do not change within one hw-run process


def _sockets(root: Path) -> list[Path]:
    """Unix sockets under a read-only system folder (a bind keeps `connect()` working)."""
    return _system_scan_cached(root)[0]


def _system_secrets(root: Path) -> list[Path]:
    """Host secret files under a read-only system folder (SEC-06a): /etc/environment and
    `*.env` / `*secret*` names, `etc` roots only — masked with an empty file like every
    `.env` in the visible tree."""
    return _system_scan_cached(root)[1]


def _system_scan_cached(root: Path) -> tuple[list[Path], list[Path]]:
    if root not in _SYSTEM_CACHE:
        _SYSTEM_CACHE[root] = _scan_system(root)
    return _SYSTEM_CACHE[root]


def _scan_system(root: Path) -> tuple[list[Path], list[Path]]:
    """(sockets, secret files) in one walk of a read-only system folder."""
    sockets, secrets = [], []
    etc = root.name == "etc"
    for here, dirs, files in os.walk(root):
        for name in (*dirs, *files):
            path = Path(here) / name
            try:
                mode = os.lstat(path).st_mode
            except OSError:
                continue
            if stat.S_ISSOCK(mode):
                sockets.append(path)
            elif etc and not stat.S_ISDIR(mode) and _etc_secret(path, root):
                secrets.append(path)
    return sockets, secrets


def _etc_secret(path: Path, root: Path) -> bool:
    name = path.name.lower()
    return path == root / "environment" or name.endswith(".env") or "secret" in name


def _folder_closed(path: Path) -> bool:
    """True only when listing or entering the folder is denied to us; any other failure is raised."""
    if os.access(path, os.R_OK | os.X_OK):
        return False
    if stat.S_ISLNK(path.lstat().st_mode):  # not walked anyway
        return False
    try:  # access() answers False for every error: ask the folder itself
        os.scandir(path).close()
        os.stat(os.path.join(path, "."))
    except PermissionError:
        return True
    return False


def _hidden_files(root: Path, object_stores: tuple[Path, ...] = (), skip: tuple[Path, ...] = (),
                  cover_closed: bool = False, config_dirs: tuple[Path, ...] = ()) -> list[Path]:
    """What the reviewer must not use inside the visible tree: every `.env*` (also `.envrc`,
    `node_modules` included) and every unix socket (a read-only mount still allows connect()).
    `skip`: folders the review gets empty (REVIEW_HIDDEN): nothing of them is seen, so they are not walked.
    `cover_closed`: a folder we may not list and enter (another user's artifacts) is returned whole and not
    walked; the caller must put an empty tmpfs over it. Not for the root itself, `config_dirs` (we read
    them ourselves), nor inside any `.git`; any scan error still refuses the launch."""
    def scan_error(exc: OSError, path: Path | None = None) -> None:
        raise HwRunError(f"review refused (confinement: refused): не удалось проверить {path if path is not None else exc.filename}: {exc.errno}") from exc

    found, closed = [], []
    for here, dirs, files in os.walk(root, onerror=scan_error):
        dirs[:] = [d for d in dirs if Path(here) / d not in skip]  # a hidden folder: no walk, no blanking
        if cover_closed and ".git" not in Path(here).relative_to(root).parts:
            for name in [d for d in dirs if d != ".git" and Path(here) / d not in config_dirs]:
                path = Path(here) / name
                try:
                    if not _folder_closed(path):
                        continue
                except OSError as exc:
                    scan_error(exc, path)
                closed.append(path)
                dirs.remove(name)
                print(f"review: папка без доступа скрыта от ревьюера: {path}", file=sys.stderr)
        if Path(here) in object_stores:  # only the known git dirs: packs are big and hold no sockets or .env
            dirs[:] = [d for d in dirs if d != "objects"]
        for name in (*dirs, *files):
            path = Path(here) / name
            try:
                if name.startswith(".env") or (not path.is_symlink() and stat.S_ISSOCK(path.lstat().st_mode)):
                    found.append(path)
            except OSError as exc:
                scan_error(exc, path)
    if closed:  # a link into a closed folder leads nowhere once it is covered, and we may not stat its target
        found = [p for p in found if not set(closed) & set(p.resolve().parents)]
    return [*closed, *found]


def _mcp_command_trusted(command: str) -> bool:
    """The server binary must live in the mounted system folders or the exported toolchain
    (the file itself and what a link points at): anything found in the work folder, /tmp or
    elsewhere never starts inside the review. A bare name is looked up on the PATH the
    review itself gets."""
    found = shutil.which(command, path=os.environ.get("PATH"))
    if not found:
        return False
    trusted = [Path(p) for p in SYSTEM_RO] + [Path.home() / rel for rel in HOME_RO]

    def inside(path: Path) -> bool:
        return any(path == root or root in path.parents for root in trusted)

    path = Path(found)
    return inside(path) and inside(Path(os.path.realpath(path)))


def _serena_tail(args: list[str]) -> list[str] | None:
    """What follows serena's required head (`--from <pinned>` or `--from=<pinned>`, exactly
    `serena`, `start-mcp-server`), or None when the arguments are not that head."""
    if len(args) >= 2 and args[0] == "--from" and SERENA_FROM_RE.fullmatch(args[1]):
        rest = args[2:]
    elif args and args[0].startswith("--from=") and SERENA_FROM_RE.fullmatch(args[0][len("--from="):]):
        rest = args[1:]
    else:
        return None
    return rest[2:] if rest[:2] == ["serena", "start-mcp-server"] else None


def _mcp_arg_banned(arg: str) -> bool:
    """One argument uvx could turn into a foreign package. Options are compared by NAME (up to
    `=`): `--with=x`, `--find-links=/x` and `-fx` are the same as their spaced forms."""
    name = arg.split("=", 1)[0]
    return (
        name.startswith(("--with", "--index"))  # --with*, --with-editable, --index-url, --index*
        or name in ("--extra-index-url", "--find-links", "--from")
        or arg.startswith("-f")  # -f and -f<value>, but not --from (two dashes)
        or "://" in arg or "git+" in arg or "file:" in arg
    )


def _mcp_args_ok(name: str, args: list[str]) -> bool:
    """serena runs exactly `uvx --from <pinned commit> serena start-mcp-server …`; every other
    server gets no `--from` at all, and no argument may name a URL, a git+ or file: spec, or one
    of uvx's dependency-source options (--with*, --index*, --extra-index-url, --find-links, -f):
    each can pull a foreign package."""
    tail = args
    if name == "serena":
        tail = _serena_tail(args)
        if tail is None:
            return False
    return not any(_mcp_arg_banned(arg) for arg in tail)


def _past_jsonc_blank(text: str, i: int) -> int:
    """Index of the first character of `text` at or after `i` that is neither JSON whitespace nor inside
    a `//` or `/* */` comment; len(text) when there is none. An unterminated block comment is a ValueError."""
    n = len(text)
    while i < n:
        if text[i] in " \t\n\r":
            i += 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError("unterminated comment")
            i = end + 2
        else:
            break
    return i


def _reject_non_finite(value: str) -> float:
    """json-хук чисел (parse_constant/parse_float): число, которое Python превращает в inf
    (1e999 или литерал Infinity), отказывает разбор — scrub_mcp пишет вычищенный файл через
    json.dumps, inf становится токеном Infinity, не JSON, и pi отвергает файл целиком (#703)."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"non-finite JSON number: {value}")
    return number


def _finite_json_int(value: str) -> int:
    """То же для целых литералов: 400-значное число float() делает inf — отказ (#703)."""
    if not math.isfinite(float(value)):
        raise ValueError(f"non-finite JSON number: {value}")
    return int(value)


def _json_settings(text: str):
    """Parsed settings — один строгий чтец для scrub_mcp и поля плана (#703): JSON, или JSON с
    `//` и `/* */` комментариями и хвостовыми запятыми, как opencode читает свой `opencode.jsonc`
    (живой файл с комментариями). BOM не снимается: BOM-файл отказывает здесь — ровно как его
    отказывает чтение scrub_mcp, так что поле не обещает ничего из файла, из-за которого запуск
    откажет. Числа, которые Python превратил бы в inf, тоже ValueError. Остальное — ValueError."""
    try:
        return _json_strict(text)
    except ValueError:
        return _json_strict(_jsonc_free(text))


def _json_strict(text: str):
    """Только JSON (как JSON.parse у pi): без комментариев и хвостовых запятых, числа конечны."""
    return json.loads(text, parse_constant=_reject_non_finite, parse_float=_reject_non_finite,
                      parse_int=_finite_json_int)


def _jsonc_free(text: str) -> str:
    """`text` as plain JSON: comments and trailing commas removed outside string literals, a run of
    whitespace and comments between two tokens becoming one space."""
    out: list[str] = []
    i, n, quoted = 0, len(text), False
    while i < n:
        ch = text[i]
        if quoted:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif ch == '"':
                quoted = False
            i += 1
            continue
        j = _past_jsonc_blank(text, i)
        if j > i:
            out.append(" ")
            i = j
            continue
        ch = text[j]
        if ch == '"':
            quoted = True
            out.append(ch)
        elif ch == ",":
            k = _past_jsonc_blank(text, j + 1)  # a comma before `}` or `]` is dropped
            if k >= n or text[k] not in "}]":
                out.append(ch)
        else:
            out.append(ch)
        i = j + 1
    return "".join(out)


def mcp_server_allowed(name, spec) -> bool:
    """Единственный предикат «сервер переживёт песочницу ревью»: scrub_mcp оставляет его в
    конфиге, поле mcp_servers_configured считает его настроенным (одна логика, без копии)."""
    if MCP_ALLOW.get(name) is None or not isinstance(spec, dict) or not isinstance(spec.get("command"), str):
        return False
    args = [a for a in spec.get("args") or [] if isinstance(a, str)]
    return (
        set(spec) <= MCP_SERVER_KEYS
        and Path(spec["command"]).name == MCP_ALLOW[name]
        and not {"url", "httpUrl", "serverUrl"} & spec.keys()
        and spec.get("type") in (None, "stdio")
        and _mcp_command_trusted(spec["command"])
        and _mcp_args_ok(name, args)
    )


def _scrub_clean(node):
    """Чистка scrub_mcp как данные на входе, данные на выходе: объявления MCP стираются, кроме
    разрешённых локальных stdio-серверов (см. scrub_mcp); поле плана прогоняет ту же чистку для
    своего review-значения — одна логика, без копии (#703)."""
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key in ("mcpServers", "mcp_servers") and isinstance(value, dict):
                out[key] = {n: v for n, v in value.items() if mcp_server_allowed(n, v)}
            elif "mcp" not in str(key).lower():
                out[key] = _scrub_clean(value)
        return out
    return [_scrub_clean(item) for item in node] if isinstance(node, list) else node


def scrub_mcp(source: Path, target: Path) -> None:
    """Write `source` (a JSON settings file) to `target` with every MCP declaration removed except the
    allowlisted local stdio servers: `mcpServers` keeps only `MCP_ALLOW` entries (name and command
    must match, no url or network type, the command resolved from a trusted folder, no URL,
    git+, file: or dependency-source argument); any other key with "mcp" in its name
    is dropped. A file that mentions MCP but cannot be parsed refuses the review — теперь и файл
    с числом, которое Python превращает в inf (строгий чтец один у scrub_mcp и поля плана, #703).
    opencode's own
    `mcp` section (`mcp.<name>`, not `mcpServers`) is such a key: a review through opencode2 has no MCP."""
    try:
        data = _json_settings(source.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:  # RecursionError: слишком глубокая вложенность
        raise HwRunError(f"review refused (confinement: refused): {source.name} mentions MCP and cannot be scrubbed") from exc

    target.parent.mkdir(parents=True, exist_ok=True)
    try:  # clean и dumps рекурсивны: глубоко вложенный (но читаемый) файл — тоже «нечитаемо»
        cleaned = json.dumps(_scrub_clean(data))
    except RecursionError as exc:
        raise HwRunError(f"review refused (confinement: refused): {source.name} mentions MCP and cannot be scrubbed") from exc
    target.write_text(cleaned, encoding="utf-8")
    target.chmod(0o600)


def _mcp_key(node) -> bool:
    """Any key with "mcp" in its name at any depth of parsed JSON settings."""
    if isinstance(node, dict):
        return any("mcp" in str(k).lower() or _mcp_key(v) for k, v in node.items())
    return any(_mcp_key(item) for item in node) if isinstance(node, list) else False


def _mentions_mcp(data: bytes) -> bool:
    """Does a settings file hold an MCP declaration? Any of: the plain bytes `mcp` (a value
    mentioning MCP still counts: the file is seen, scrub_mcp decides by keys), a parsed-JSON
    key at any depth (`m\\u0063pServers` hides no literal bytes but is the same key), or,
    when the JSON will not parse, a `\\u` escape we could not look into (scrub_mcp then
    refuses the review on the same unreadable file: fail closed)."""
    if b"mcp" in data.lower():
        return True
    try:
        return _mcp_key(json.loads(data))
    except (ValueError, RecursionError):  # RecursionError: сама проверка ключей рекурсивна
        return b"\\u" in data


def _file_mentions_mcp(path: Path, max_size: int | None = None, missing_ok: bool = True) -> bool:
    """True when `path` is a readable regular file (within `max_size` if given) mentioning MCP.
    Missing path, a folder or a socket (codex: app-server-control.sock -> daemon socket): False; with missing_ok=False (a file already listed by the scan)
    a vanished path is refused: it could return before the overlay is mounted (review #845). Any other non-regular file (FIFO, socket, device) is refused
    without reading: its content cannot be checked (review #845). Any read/stat failure refuses
    confinement without leaking raw OSError text."""
    try:
        try:
            st = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            if missing_ok:
                return False  # nothing there, a dangling link, or a parent that is a file
            raise HwRunError(f"review refused (confinement: refused): {path} vanished during the scan") from None
        if stat.S_ISDIR(st.st_mode) or stat.S_ISSOCK(st.st_mode):
            return False  # a socket cannot be opened as a file: no config can come from it
        if not stat.S_ISREG(st.st_mode):
            raise HwRunError(f"review refused (confinement: refused): {path} is not a regular file")
        if max_size is not None and st.st_size > max_size:
            return False
        return _mentions_mcp(path.read_bytes())
    except OSError as exc:
        raise HwRunError(f"review refused (confinement: refused): cannot read {path} ({type(exc).__name__})") from exc


def _is_link(path: Path) -> bool:
    """is_symlink() whose lstat failure (lost access between listing and lstat) is a refusal."""
    try:
        return path.is_symlink()
    except OSError as exc:
        raise HwRunError(f"review refused (confinement: refused): cannot read {path} ({type(exc).__name__})") from exc


def _mcp_files(folder: Path, _seen: frozenset = frozenset(), skip: tuple[Path, ...] = (), noskip: bool = False):
    """Settings files under a program folder that mention MCP (plain JSON, small, shallow).
    `skip`: folders the review gets empty (REVIEW_HIDDEN), so nothing of them is seen.
    `noskip`: past a symlink MCP_SCAN_SKIP no longer applies (a linked `cache` could hide a
    config), so the link target is walked in full, with the same depth and size limits."""
    for here, dirs, files in os.walk(folder):
        depth = len(Path(here).relative_to(folder).parts)
        dirs[:] = [d for d in dirs if (noskip or d.lower() not in MCP_SCAN_SKIP) and depth < MCP_SCAN_DEPTH and Path(here) / d not in skip]
        for d in dirs:  # a linked folder is not walked: refuse when its target holds an MCP config
            link = Path(here) / d
            if _is_link(link) and link.resolve() not in _seen and any(True for _ in _mcp_files(link.resolve(), _seen | {folder.resolve()}, skip, noskip=True)):
                raise HwRunError(f"review refused (confinement: refused): {link} is a symlink to a folder with an MCP config")
        for name in files:
            path = Path(here) / name
            if _is_link(path):  # a link can point at a config of any name: fail closed
                # instructions and logs are not configs (agy: cli.log -> log/cli-<time>.log mentions MCP)
                if not (path.suffix.lower() in NOT_CONFIG and path.resolve().suffix.lower() in NOT_CONFIG) and _file_mentions_mcp(path, MCP_SCAN_MAX):
                    raise HwRunError(f"review refused (confinement: refused): {path} is a symlink to an MCP config")
            elif name.endswith((".json", ".jsonc")) and _file_mentions_mcp(path, MCP_SCAN_MAX, missing_ok=False):
                yield path


class RouteRefusal(HwRunError):
    """A confinement refusal specific to the host or route, not the project."""


_HW_RUN_JOB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")


def _host_home() -> Path:
    """The passwd home of this uid (not $HOME): Claude installs live there, not in a review tmpfs."""
    try:
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):  # pwd missing on some platforms; tests without a passwd entry
        return Path.home()


def _claude_ro_bind(host_home: Path) -> list[str]:
    """Bind exactly the resolved Claude binary read-only at its real path (not its parent).

    The launcher under ~/.local/bin is already in HOME_RO; this makes the symlink target
  reachable without mounting ~/.local/share/claude or ~/.local/share. Only the one file
    is bound; check-to-bind races remain possible for the host owner (see spec)."""
    link = host_home / ".local/bin/claude"
    if not link.is_symlink():
        raise RouteRefusal(f"review refused (confinement: refused): {link} is not a symlink")
    target = os.readlink(link)
    if not os.path.isabs(target):
        raise RouteRefusal(f"review refused (confinement: refused): {link} target is not absolute")
    program = Path(target)
    # The literal versions path, compared without resolving: a resolved comparison would
    # accept a moved install (a symlinked versions directory) and bind a file outside it.
    versions = host_home / ".local/share/claude/versions"
    if program.parent != versions:
        raise RouteRefusal(f"review refused (confinement: refused): {link} target is outside claude versions")
    # every directory from the host home down to versions must be real (no symlink on the
    # path), otherwise the bound file lives wherever the link points, outside this tree
    for step in (host_home, host_home / ".local", host_home / ".local/share",
                 host_home / ".local/share/claude", versions):
        if step.is_symlink():
            raise RouteRefusal(f"review refused (confinement: refused): {step} is a symlink")
        if not step.is_dir():
            raise RouteRefusal(f"review refused (confinement: refused): {step} is not a real directory")
    if program.is_symlink():
        raise RouteRefusal(f"review refused (confinement: refused): {program} is a symlink")
    try:
        st = program.stat()
    except OSError as exc:
        raise RouteRefusal(f"review refused (confinement: refused): {program} is missing ({type(exc).__name__})") from exc
    if not stat.S_ISREG(st.st_mode):
        raise RouteRefusal(f"review refused (confinement: refused): {program} is not a regular file")
    if st.st_uid != os.getuid():
        raise RouteRefusal(f"review refused (confinement: refused): {program} is not owned by the host user")
    if stat.S_IMODE(st.st_mode) & (stat.S_IWGRP | stat.S_IWOTH):
        raise RouteRefusal(f"review refused (confinement: refused): {program} is group- or world-writable")
    path = str(program)
    return ["--ro-bind", path, path]


@contextlib.contextmanager
def _route_refusal():
    try:
        yield
    except HwRunError as exc:
        raise RouteRefusal(str(exc)) from exc


def bwrap_prefix(tools: tuple[str, str], exe: str, cwd: Path, job: Path, extra_env: dict | None = None,
                 timings: dict | None = None, *, probe_home: Path | None = None) -> list[str]:
    """pasta + bwrap in front of a review task or an isolated model probe. Writable: `<job>/scratch`, /tmp, the
    empty HOME and overlay layers over the program's own folders. Network: internet only.
    `timings` (SPD-02): сюда складываются секунды стадий подготовки (mcp_scan, hidden_walk,
    git_configs) — time.monotonic, без новых зависностей; None — не меряем."""
    pasta, bwrap = tools
    laps: dict[str, float] = {}

    @contextlib.contextmanager
    def stage(name: str):
        start = time.monotonic()
        try:
            yield
        finally:
            laps[name] = laps.get(name, 0.0) + (time.monotonic() - start)

    home = Path.home()
    scratch = job / "scratch"
    scratch.mkdir(mode=0o700, exist_ok=True)
    empty = job / "empty"  # an empty regular file: a bound /dev/null is a device and nodev mounts refuse it
    empty.touch(mode=0o400)
    # The caller supplies a new empty directory for a probe. Never discover and bind an ancestor Git repo.
    top, common = (cwd, None) if probe_home is not None else _git_dirs(cwd)
    refuse_unsafe_workdir(top, common, cwd)
    # Use the host IDs so a nested bwrap can set up its UID map without capabilities in the outer sandbox.
    args = [bwrap, "--unshare-user", "--unshare-pid", "--unshare-ipc", "--die-with-parent", "--new-session",
            "--uid", str(os.getuid()), "--gid", str(os.getgid()), "--cap-drop", "ALL", "--clearenv"]
    args += _system_mounts()
    args += ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run", "--tmpfs", "/var"]
    args += _ci_dns_bind(job)
    home_ro = HOME_RO
    services = SERVICE_DIRS[exe]
    hidden_dirs = tuple(home / rel for rel in REVIEW_HIDDEN.get(exe, ()))
    if probe_home is None:
        args += ["--tmpfs", str(home)]
    else:
        args += ["--bind", str(probe_home), str(home)]
        services, hidden_dirs = (), ()
        home_ro = (".local/bin", ".local/opt", ".local/lib")
        if exe == "cursor-agent":
            home_ro += (".local/share/cursor-agent",)
        for rel in PROBE_AUTH[exe]:
            source = home / rel
            if source.is_file() and source.resolve() == source:
                args += ["--ro-bind", str(source), str(source)]
    for rel in (*home_ro, *services, *hidden_dirs):  # a link here could expose any folder (`~/.pi -> ~`): fail closed
        path = home / rel
        if path.is_symlink() or (probe_home is not None and path.resolve() != path):
            raise RouteRefusal(f"review refused (confinement: refused): {path} is a symlink")
    for rel in home_ro:
        if (home / rel).exists():
            args += ["--ro-bind", str(home / rel), str(home / rel)]
    if exe == "claude":
        args += _claude_ro_bind(_host_home())
    for folder in (top, common):
        if folder is not None:
            args += ["--ro-bind", str(folder), str(folder)]
    args += ["--bind", str(scratch), str(scratch)]
    for n, rel in enumerate(services):
        src = home / rel
        if not src.is_dir():
            continue
        layer = job / "overlay" / str(n)
        (layer / "upper").mkdir(parents=True, mode=0o700, exist_ok=True)
        (layer / "work").mkdir(mode=0o700, exist_ok=True)
        with stage("mcp_scan"), _route_refusal():
            fresh = REVIEW_FRESH.get(exe, {}).get(rel, {})
            for file in _mcp_files(src, skip=hidden_dirs):
                if file.relative_to(src).as_posix() not in fresh:
                    scrub_mcp(file, layer / "upper" / file.relative_to(src))
            for name, text in fresh.items():  # the review's own empty store instead of the user's
                target = layer / "upper" / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
                target.chmod(0o600)
        args += ["--overlay-src", str(src), "--overlay", str(layer / "upper"), str(layer / "work"), str(src)]
        with stage("hidden_walk"), _route_refusal():
            for sock in _hidden_files(src, skip=hidden_dirs):  # live: ~/.cursor holds worker.sock files; mounted after the overlay
                if not sock.is_dir():
                    args += ["--ro-bind", str(empty), str(sock)]
        for folder in hidden_dirs:  # last: it covers whatever was mounted inside it
            if folder.is_dir() and src in folder.parents:
                args += ["--tmpfs", str(folder)]
    with stage("mcp_scan"):
        # a config inside the repo is read-only: bind a filtered copy over it, in every folder from the
        # repo top down to the work folder (opencode reads `opencode.json(c)` along that chain)
        chain = [cwd, *cwd.parents]
        folders = chain[:chain.index(top) + 1][::-1] if top in chain else [top, cwd]
        for folder in dict.fromkeys(folders):
            for rel in PROJECT_MCP_FILES:
                cfg = folder / rel
                if _is_link(cfg) and _file_mentions_mcp(cfg):
                    raise HwRunError(f"review refused (confinement: refused): {cfg} is a symlink to an MCP config")
                if _file_mentions_mcp(cfg):
                    filtered = job / "overlay" / "project" / str(folder).lstrip("/") / rel
                    scrub_mcp(cfg, filtered)
                    args += ["--ro-bind", str(filtered), str(cfg)]
    bound = [f for f in (top, common) if f is not None]
    with stage("git_configs"):
        for conf in _git_configs(top, common):
            filtered = job / "overlay" / "git" / str(conf).lstrip("/")
            args += ["--ro-bind", str(filtered), str(conf)]
            scrub_git_config(conf, filtered)
            for inc in git_includes(conf, bound):  # files reached through includes, if we bound them, are emptied
                args += ["--ro-bind", str(empty), str(inc)]
    exported = [home / rel for rel in home_ro if (home / rel).is_dir()]  # a socket there would stay reachable
    system = [Path(x) for x in SYSTEM_RO if Path(x).is_dir() and not Path(x).is_symlink()]  # /etc, /opt: sockets too
    config_dirs = tuple(folder / rel for folder in folders for rel in PROJECT_MCP_DIRS)
    with stage("hidden_walk"):
        hidden = [*(p for folder in system for p in (*_sockets(folder), *_system_secrets(folder))),
                  *(p for folder in exported for p in _hidden_files(folder)), *_hidden_files(top, (top / ".git",), cover_closed=True, config_dirs=config_dirs), *(_hidden_files(common, (common,)) if common is not None else [])]
    for path in dict.fromkeys(p.resolve() for p in hidden):  # bwrap cannot mount on a symlink
        if path.is_dir():
            args += ["--tmpfs", str(path)]
        elif path.exists():
            args += ["--ro-bind", str(empty), str(path)]
    args += ["--remount-ro", "/var", "--remount-ro", "/run",  # the tmpfs only holds mount points; its submounts keep their mode
             "--remount-ro", "/"]  # the root tmpfs too: a path outside /var (HOME=/home/runner) is not a writable side door
    env = {name: os.environ[name] for name in ENV_ALLOW if name in os.environ}
    env |= {"HOME": str(home), "TMPDIR": "/tmp", "PWD": str(cwd), **(extra_env or {})}
    for name, value in sorted(env.items()):
        args += ["--setenv", name, value]
    if probe_home is not None:
        args += ["--chdir", str(cwd)]
    if timings is not None:  # SPD-02: секунды стадий подготовки review
        timings.update({name: round(value, 3) for name, value in laps.items()})
    return _net_wrap(pasta, args)


def launch_env(wrap, child_env: dict, cwd) -> dict:
    """Environment of the process we start. Behind the sandbox it is EMPTY: the wrapper's own
    environment is readable inside (`/proc/1/environ`), the program gets its whitelist from `--setenv`.
    Unwrapped (implementation, catalog and proof calls) it is WORKER_ENV_ALLOW plus the adapter's own."""
    if wrap:
        return {}
    return {**worker_env(), **child_env, **({"PWD": str(cwd)} if cwd is not None else {})}


def worker_env() -> dict[str, str]:
    """The WORKER_ENV_ALLOW part of this process's environment (values copied, never printed).
    Also used for git reads of the agent's work folder: a filter or hook the agent left there
    runs inside git and must not see the coordinator's tokens."""
    return {name: os.environ[name] for name in WORKER_ENV_ALLOW if name in os.environ}


def drop_layers(job: Path) -> None:
    """Delete the overlay layers of a review (also after an error or cancel); scratch stays as a record."""
    root = job / "overlay"
    if root.exists():
        # overlayfs leaves a mode-000 `work/work`, programs leave 0555 folders: open each one first
        for here, dirs, _files in os.walk(root):
            for name in dirs:
                if not (Path(here) / name).is_symlink():  # a link made by the program must not lead outside
                    os.chmod(Path(here) / name, 0o700)
        shutil.rmtree(root)


# --- комплекты запуска (#666) ------------------------------------------------------------------


KIT_REASON_LIMIT = 256  # причина выбора узкого комплекта — как причины в хранилище оценок


def _kit_reason_problem(kit_reason: str | None) -> str | None:
    """Правило текста причины комплекта — как у причин в хранилище оценок (hw_scores
    TEXT_FIELDS): строка до 256 знаков, без управляющих символов. None — текст годен
    (или причины нет), строка — что не так; само значение в отказе не повторяется:
    в причине может быть секрет."""
    if kit_reason is None:
        return None
    if not isinstance(kit_reason, str) or not kit_reason:
        return "пустая причина"
    if len(kit_reason) > KIT_REASON_LIMIT or any(ord(ch) < 32 or ch == "\x7f" for ch in kit_reason):
        return f"причина — строка до {KIT_REASON_LIMIT} знаков, без управляющих символов"
    return None


def kits_table() -> dict:
    """Таблица комплектов из реестра (models.yaml, ключ hw_run_kits): данные, не код. Реестр
    не читается или без таблицы — пусто: остаётся полный комплект, прежнее поведение."""
    try:
        data = _yaml_by_text(model_registry().registry_path().read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, model_registry().RegistryError):
        return {}
    table = data.get("hw_run_kits") if isinstance(data, dict) else None
    return table if isinstance(table, dict) else {}


def kit_entry(cli: str, kit: str) -> dict:
    """Части комплекта для программы: {flags, skills, prompt, mcp} из таблицы реестра. full —
    прежнее поведение: без сужения (mcp — None: всё настроенное), доступен каждой программе без
    таблицы; гардрейлы входят в каждый комплект (спека #659), поэтому full несёт тот же
    закреплённый блок, что bare. Неизвестный комплект и недоступный для программы — отказ,
    без подмены на full (ADR 0001): значения из проверенных словарей в сообщении не секрет."""
    if kit == DEFAULT_KIT:
        # тот же текст-файл из KIT_PROMPT_PARTS, что у bare: одна копия, без дубля
        return {"flags": [], "skills": [], "prompt": [KIT_PROMPT_PARTS["guardrails"]], "mcp": None}
    entry = kits_table().get(kit)
    if entry is None:
        raise HwRunError("неизвестный комплект")  # значение не повторяется: может быть секретом
    programs = entry.get("programs")
    if not isinstance(programs, list) or cli not in programs:
        shown = ", ".join(map(str, programs)) if isinstance(programs, list) else "нет"
        why = (entry.get("unavailable") or {}).get(cli) if isinstance(entry.get("unavailable"), dict) else None
        reason = f"; причина: {why}" if isinstance(why, str) and why else ""  # запись поиска из реестра (#668)
        raise HwRunError(f"комплект {kit} недоступен для {cli}; доступен для: {shown}{reason}")
    flags = (entry.get("flags") or {}).get(cli, []) if isinstance(entry.get("flags"), dict) else []
    if not _kit_flags_ok(flags):
        raise HwRunError(f"реестр: hw_run_kits {kit}: flags {cli} — список флагов, за флагом — его значение")
    skill_names = (entry.get("skills") or {}).get(cli, []) if isinstance(entry.get("skills"), dict) else []
    if not isinstance(skill_names, list) or any(name not in KIT_SKILL_FILES for name in skill_names):
        raise HwRunError(f"реестр: hw_run_kits {kit}: skills {cli} — имена из {sorted(KIT_SKILL_FILES)}")
    prompt = entry.get("prompt") or []
    if not isinstance(prompt, list) or any(name not in KIT_PROMPT_PARTS for name in prompt):
        raise HwRunError(f"реестр: hw_run_kits {kit}: prompt — имена из {sorted(KIT_PROMPT_PARTS)}")
    mcp = (entry.get("mcp") or {}).get(cli) if isinstance(entry.get("mcp"), dict) else None
    if mcp is not None and (not isinstance(mcp, list)
                            or not all(isinstance(name, str) and name for name in mcp)):
        raise HwRunError(f"реестр: hw_run_kits {kit}: mcp {cli} — список имён серверов")
    return {"flags": list(flags),
            "skills": [KIT_SKILL_FILES[name] for name in skill_names],
            "prompt": [KIT_PROMPT_PARTS[name] for name in prompt],
            "mcp": None if mcp is None else list(mcp)}


def _kit_flags_ok(flags) -> bool:
    """Флаги комплекта: каждый элемент — строка-флаг или значение предыдущего флага
    (--exclude-tools несёт список шаблонов следующим элементом); значение не начинается с --."""
    if not isinstance(flags, list) or not all(isinstance(f, str) and f for f in flags):
        return False
    takes_value = False
    for flag in flags:
        if flag.startswith("--"):
            takes_value = True  # флаг может нести значение в следующем элементе
        elif takes_value:
            takes_value = False
        else:
            return False
    return True


def kits_for_cli(cli: str) -> tuple[str, ...]:
    """Комплекты, которые kit_entry запустит на этой программе (#669, для подсказки suggest):
    полный доступен всегда, остальные — из таблицы реестра с программой в programs. Тот же
    единственный источник, что у запуска: подсказка не советует то, что запуск отверг бы."""
    names = [DEFAULT_KIT]
    for name, entry in sorted(kits_table().items()):
        programs = entry.get("programs") if isinstance(entry, dict) else None
        if isinstance(programs, list) and cli in programs:
            names.append(name)
    return tuple(names)


def kit_prompt_parts(cli: str, kit: str, warnings: list | None = None, *, emit: bool = True):
    """(метка, id, текст, это_скилл) частей промпта комплекта: текстовые части таблицы и
    тексты скиллов комплекта (скилл едет и файлом/папкой --skill, и текстом: pi по --skill
    видит только описание). Отказ комплекта поднимается и здесь: план не собирается частично."""
    entry = kit_entry(cli, kit)
    parts = []
    for path, part_id, sha in entry["prompt"]:
        label = part_id.split("@")[0]
        parts.append((label, part_id, pinned_text(path, sha, label, warnings, emit=emit), False))
    for path, skill_id, sha, _load in entry["skills"]:
        label = skill_id.split("@")[0] + " skill"
        parts.append((label, skill_id, pinned_text(path, sha, label, warnings, emit=emit), True))
    return parts


def kit_argv(cli: str, kit: str) -> list[str]:
    """Аргументы argv комплекта: флаги сужения из таблицы (со значениями) и --skill
    <путь или папка> для каждого скилла (pi грузит файл и при --no-skills)."""
    entry = kit_entry(cli, kit)
    args = list(entry["flags"])
    for _path, _skill_id, _sha, load_path in entry["skills"]:
        args += ["--skill", str(load_path)]
    return args


def kit_mcp_servers(cli: str, kit: str, task_mode: str) -> list[str] | None:
    """Серверы MCP, которые допускает этот запуск (#667): состав комплекта из таблицы минус
    серверы, чьи инструменты выключают его флаги --exclude-tools (шаблоны mcp__<сервер>__*),
    минус имена вне MCP_ALLOW в ревью (песочница scrub_mcp их стирает). None — комплект не
    сужает MCP (полный: всё настроенное), [] — ни одного. Это верхняя граница: сервер, которого
    нет в конфиге машины или чью команду scrub_mcp отклонит при запуске, не подключится —
    что подключилось на деле, показывает живой замер."""
    enabled = kit_entry(cli, kit)["mcp"]
    if enabled is None:
        return None
    flags = kit_entry(cli, kit)["flags"]
    excluded = set()
    for i, flag in enumerate(flags):
        if flag == "--exclude-tools" and i + 1 < len(flags):
            for pattern in flags[i + 1].split(","):
                pattern = pattern.strip()
                if pattern.startswith("mcp__") and pattern.endswith("__*"):
                    excluded.add(pattern[len("mcp__"):-len("__*")])
    kept = [name for name in enabled if name not in excluded]
    if task_mode == "implementation":
        return kept  # песочницы нет: конфиг не чистится
    return [name for name in kept if name in MCP_ALLOW]  # scrub_mcp в review


def _mcp_file_servers(path: Path, scrub: bool = False):
    """Read a bounded regular file without following symlinks. `scrub=True` — то, что pi реально
    увидит в review: файл прогоняется через чистку scrub_mcp и её вывод разбирается тем же
    строгим чтецом (один чтец у поля и scrub_mcp, #703). BOM не снимается: чтец общий,
    BOM-файл отказывает обоим."""
    fd = None
    try:
        parts = path.absolute().parts
        fd = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY)
        for part in parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        child = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        os.close(fd)
        fd = child
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "unknown", None
        with os.fdopen(fd, "rb") as stream:
            fd = None
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return "unknown", None

        text = raw.decode("utf-8")  # BOM остаётся: отказ — как у чтения scrub_mcp (#703)
        if scrub:  # pi читает то, что записал scrub_mcp: поле оценивает его вывод тем же чтецом
            # scrub_mcp читает read_text: универсальные переводы строк, \r и \r\n -> \n
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            data = _json_settings(json.dumps(_scrub_clean(_json_settings(text))))
        else:  # без чистки pi читает сам файл строгим JSON.parse: JSONC он отвергает целиком
            data = _json_strict(text)
    except FileNotFoundError:
        return "missing", None
    except (OSError, ValueError, RecursionError):
        return "unknown", None
    finally:
        if fd is not None:
            os.close(fd)
    if not isinstance(data, dict) or ("mcpServers" in data and not isinstance(data["mcpServers"], dict)):
        return "form", None
    return "ok", data.get("mcpServers", {})


def configured_mcp_servers(cli: str, task_mode: str, workdir: Path, *, project_trusted: bool = True) -> list[str] | None:
    """Conservative lower bound of configured MCP names; None means unknown."""
    load = MCP_LOAD_FILES.get(cli)
    if load is None:
        return None
    files = [("global", Path.home() / rel) for rel in load["home"]]
    if project_trusted:
        files += [("project", workdir / rel) for rel in load["project"]]
    entries = {}
    namespaces = {}
    try:
        for scope, path in files:
            status, servers = _mcp_file_servers(path, scrub=task_mode != "implementation")
            if status == "unknown":
                return None
            if status != "ok":
                continue
            if task_mode != "implementation":
                servers = {name: spec for name, spec in servers.items() if mcp_server_allowed(name, spec)}
            for name, spec in servers.items():
                namespace = name.replace("-", "_")
                namespaces.setdefault(namespace, set()).add(name)
                if scope == "project" and isinstance(spec, dict) and not ({"command", "url", "type"} & spec.keys()):
                    if name in entries:
                        if set(spec) <= {"enabled"} and isinstance(spec.get("enabled"), bool):
                            if entries[name] is not None:
                                entries[name] = {**entries[name], **spec}
                        else:
                            entries[name] = None
                    continue
                valid = (
                    _MCP_SERVER_NAME_RE.fullmatch(name) and len(name) <= 64
                    and isinstance(spec, dict) and set(spec) <= {"command", "args", "enabled", "type"}
                    and isinstance(spec.get("command"), str) and bool(spec["command"])
                    and "\0" not in spec["command"]  # транспорт pi argv с NUL отвергнет (#703)
                    and ("args" not in spec or (isinstance(spec["args"], list)
                         and all(isinstance(arg, str) and "\0" not in arg for arg in spec["args"])))
                    and ("type" not in spec or spec["type"] == "stdio")
                    and ("enabled" not in spec or isinstance(spec["enabled"], bool))
                )
                entries[name] = spec if valid else None
    except (TypeError, ValueError, OSError, RecursionError):
        return None
    return [name for name, spec in entries.items()
            if spec is not None and spec.get("enabled", True)
            and len(namespaces[name.replace("-", "_")]) == 1]


def build_argv(
    agent_id: str,
    prompt: str,
    effort: str | None = None,
    timeout_s: float | None = None,
    *,
    model: str | None = None,
    workspace: Path | str | None = None,
    kit: str = DEFAULT_KIT,
    task_mode: str | None = "implementation",
) -> list[str]:
    """The implementation argv (the shared background service for opencode2); `task_mode="review"`
    adds what a review needs (`--standalone`)."""
    plan = resolve_plan(agent_id, model, effort)
    return argv_for(plan, prompt, timeout_s, workspace=workspace, kit=kit, task_mode=task_mode)


def _pi_positional(prompt: str) -> str:
    """pi reads a positional argument starting with @ as a FILE to attach (any path, also outside
    the workdir) and one starting with - as an option. A task text that starts that way gets a
    newline in front, which is still the same text for the model."""
    return "\n" + prompt if prompt.startswith(("@", "-")) else prompt


HERMES_KEY_REST = timedelta(hours=24)  # квота ключа кончилась или ключ отвергнут: папка отдыхает


def _hermes_key_mark(folder: str) -> str:
    """Имя отметки папки ключа в limits.json; снять раньше срока — `hw-run limits clear <имя>`."""
    return "hermes-key-" + folder.strip("/").replace("/", "-")


def hermes_key_folder(conf: dict) -> str:
    """Папка ключа для запуска: первая по порядку, у которой нет отметки отказа. Ротация как у
    пула fill_first. Hermes видит один ключ: пул он держал бы на диске рядом с исполнителем."""
    blocks = hw_limits.active()
    for folder in conf["secrets"]["paths"]:
        if hw_limits.reason(_hermes_key_mark(folder), blocks) is None:
            return folder
    raise HermesRefused("ключи OpenAI для hermes на паузе: квота кончилась или ключ отвергнут "
                        "(снять — hw-run limits clear hermes-key-<папка>)")


def _hermes_key_rest(argv: list[str], reason: str | None, job_id: str) -> None:
    """Отказ по квоте или ключу: папка, с которой шёл запуск, отдыхает; следующее задание берёт
    другую. Предел частоты (rate_limited) ключ не меняет."""
    if reason in ("limit", "auth") and "--source" in argv:
        folder = argv[argv.index("--source") + 1].rpartition(":")[0]
        hw_limits.remember(_hermes_key_mark(folder), hw_limits.now() + HERMES_KEY_REST, job_id)


def _hermes_key_refresh(argv: list[str]) -> None:
    """Команда собрана до очереди на слот. Если за это время соседнее задание поставило её ключ на
    паузу, запуск берёт следующую папку; свободной нет — HermesRefused."""
    at = argv.index("--source") + 1
    folder, _, key = argv[at].rpartition(":")
    if hw_limits.reason(_hermes_key_mark(folder), hw_limits.active()) is not None:
        argv[at] = f"{hermes_key_folder(spend_cap.settings())}:{key}"


def hermes_key_prefix() -> list[str]:
    """argv-префикс, подводящий ключ платного API (issue #1124): hw-secrets run с адресом из
    одного места настройки (блок hermes: ростера). Значение ключа не проходит через hw-run:
    hw-secrets ставит его в окружение одного ребёнка (exec). --source выбирает из папки
    адреса ровно именованный ключ: лишние секреты папки до Hermes не доходят."""
    try:
        conf = spend_cap.settings()
    except spend_cap.SpendError as exc:
        raise HwRunError(str(exc)) from None
    secrets = conf["secrets"]
    return ["hw-secrets", "run", "--project", secrets["project"], "--env", secrets["env"],
            "--source", f"{hermes_key_folder(conf)}:{secrets['key']}", "--"]


def _hermes_limits() -> dict:
    """Предел ходов и окно — один снимок на запуск: argv, config.yaml, бронь, надзор и итог считают
    по нему. Между ними задание может долго ждать слота, а roster за это время — измениться."""
    try:
        return spend_cap.settings()["limits"]
    except spend_cap.SpendError as exc:
        raise HwRunError(str(exc)) from None


def argv_for(
    plan: dict,
    prompt: str,
    timeout_s: float | None = None,
    *,
    workspace: Path | str | None = None,
    kit: str = DEFAULT_KIT,
    task_mode: str | None = None,
    hermes_limits: dict | None = None,
) -> list[str]:
    exe, model = plan["cli"], plan["resolved_model_id"]
    token = plan["native_effort_token"]
    if exe == "codex":
        # No user/project hooks in read-only review: host hook scripts are absent inside bwrap.
        mode = (["-s", "read-only", "-c", 'approval_policy="never"', "-c", "features.hooks=false"]
                if task_mode == "review"
                else ["--dangerously-bypass-approvals-and-sandbox"])
        return ["codex", "exec", *mode, "-m", model,
                *(["-c", f"model_reasoning_effort={token}"] if token else []),
                "-C", str(workspace if workspace is not None else Path.cwd()), "--json", prompt]
    if exe == "claude":
        if task_mode == "review":
            # No user/project settings: hooks outside the sandbox must not run (hw_review Claude receipt).
            mode = ["--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
                    "--permission-mode", "plan",
                    "--disallowedTools", "Edit,Write,NotebookEdit,MultiEdit"]
        else:
            mode = ["--dangerously-skip-permissions"]
        # every mode: no session files appear on the host (35139088 had it for all modes)
        return ["claude", "-p", "--output-format", "json", *mode, "--no-session-persistence",
                "--model", model, *(["--effort", token] if token else []), prompt]
    if exe == "pi":
        kit_args = kit_argv(exe, kit)
        # MCP-расширение при --no-mcp бесполезно (круг 2 #666): узкий комплект без MCP
        # не грузит и builtin:mcp; остальные встроенные расширения остаются при любом комплекте.
        extensions = [name for name in PI_BUILTIN_EXTENSIONS
                      if not (name == "builtin:mcp" and "--no-mcp" in kit_args)]
        return [
            "pi",
            "--mode",
            "json",
            "--no-session",
            "--tools",
            ",".join(PI_TOOLS),
            "--no-extensions",
            *(arg for name in extensions for arg in ("-e", name)),
            *kit_args,  # сужение комплекта: у full — пусто, argv прежний
            "--approve",
            "--no-prompt-templates",
            "--no-themes",
            "--provider",
            plan["provider"],
            "--model",
            model,
            *(["--thinking", token] if token else []),
            _pi_positional(prompt),
        ]
    if exe == "opencode2":
        # `run` has no --variant ("Unrecognized flag", 25.10); the variant rides on the model as
        # `-m provider/model#variant` (confirmed by the session export). -m is mandatory:
        # without it opencode2 silently used another model (smoke 25.10). --auto: no questions.
        # --standalone everywhere but implementation (owner 30.11): without it `run` joins the
        # background service (`opencode serve --service`), which works outside the review sandbox
        # (live 28.10: its shell wrote to the repo and read .env). A private server runs in this
        # process, inside bwrap, and ends with it; implementation keeps the shared service.
        return ["opencode2", "run", *(["--standalone"] if task_mode != "implementation" else []),
                "--auto", "--format", "json", "-m",
                f"{model}#{token}" if token else model, prompt]
    if exe == "agy":
        # agy requires a finite print timeout; the supervisor independently watches stalls.
        if timeout_s is None:
            print_timeout = AGY_NO_LIMIT_S
        else:
            print_timeout = max(int(timeout_s) - AGY_PRINT_TIMEOUT_MARGIN_S, 1)
        return [
            "agy",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--output-format",
            "json",
            "--print-timeout",
            f"{print_timeout}s",
            "--model",
            model,
            "--print",
            prompt,
        ]
    if exe == "cursor-agent":
        return [
            "cursor-agent",
            "-p",
            "--output-format",
            "stream-json",
            "--yolo", "--approve-mcps", "--sandbox", "disabled",
            "--trust",
            "--workspace",
            str(workspace if workspace is not None else Path.cwd()),
            "--model",
            model,
            prompt,
        ]
    if exe == "hermes":
        # `chat -Q`, а не `-z`: проба 23.12 (0.21.1) показала, что -z не передаёт ни предел ходов,
        # ни --reasoning. Перевод строки перед «-» — как у pi: argparse примет промпт за флаг.
        # --yolo — флаг обхода самой программы, его ставит только hw-run (владелец 28.10).
        max_turns = (hermes_limits or _hermes_limits())["max_turns"]
        return [*hermes_key_prefix(), "hermes", "chat", "-Q", "--yolo", "-t", "terminal,file",
                "--provider", "openai-api", "--model", model,
                *(("--reasoning", token) if token else ()),
                "--max-turns", str(max_turns),
                "-q", _pi_positional(prompt)]
    raise HwRunError(f"{plan['agent']}: no adapter for {exe}")


def _substitution_fields(plan: dict) -> dict:
    """Поля замены модели (есть только у плана замены): с ними пишутся квитанция, событие и итог."""
    return {k: plan[k] for k in ("substituted_from", "substitution_reason") if k in plan}


def _prepare_launch(plan: dict, prompt: str, school: str, task_mode: str, *, emit: bool,
                    kit: str = DEFAULT_KIT) -> tuple[str, list[str], list[str]]:
    if "\0" in prompt:
        raise HwRunError("prompt contains NUL (\\0); CLI argv cannot include it")
    if not prompt.strip():
        # Пустой ввод (#741): исполнитель (codex exec и остальные) получает пустое задание
        # и отвечает пустым ходом; отказ до песочницы, папки задания и запуска.
        raise HwRunError("prompt is empty; give the task text")
    warnings: list[str] = list(plan["warnings"])
    # Отказ комплекта (неизвестный, недоступный программе) — здесь: до песочницы и папки задания.
    preamble, delivered = _skill_preamble(plan["cli"], warnings, school, emit=emit, kit=kit,
                                          task_mode=task_mode)
    if len((preamble + prompt).encode("utf-8")) > MAX_FINAL_PROMPT_BYTES:
        raise HwRunError(f"prompt with the skill preamble is over {MAX_FINAL_PROMPT_BYTES} B")
    return preamble, warnings, delivered


# Контекстные источники, которые программа читает на старте — насколько это известно статически
# (#664). Замер стартового контекста (живой запуск, делает координатор после слияния) сверяет
# вход программы с этим списком и preamble_bytes. Пути без «~» — от рабочей папки; отсутствие
# файла не ошибка, список — верхняя граница известного, не гарантия.
CONTEXT_SOURCES = {
    "pi": ["AGENTS.md (рабочая папка и родители)", "~/.pi/agent/AGENTS.md",
           "~/.pi/agent/skills", "~/.agents/skills"],
    "opencode2": ["AGENTS.md (рабочая папка и родители)", "глобальный и проектный opencode.json(c)"],
    "agy": ["AGENTS.md (рабочая папка и родители)"],
    "hermes": ["AGENTS.md (рабочая папка и родители)"],
    "cursor-agent": ["AGENTS.md (рабочая папка и родители)", ".cursor/rules"],
}


# Какой флаг сужения комплекта (kit_argv) отключает источник из CONTEXT_SOURCES: у pi
# --no-context-files убирает файлы контекста (AGENTS.md), --no-skills — каталоги навыков.
# Источника нет в таблице — ни один комплект его не отключает.
CONTEXT_DISABLE_FLAG = {
    "AGENTS.md (рабочая папка и родители)": "--no-context-files",
    "~/.pi/agent/AGENTS.md": "--no-context-files",
    "~/.pi/agent/skills": "--no-skills",
    "~/.agents/skills": "--no-skills",
}


def _codex_final_path(job: Path, task_mode: str) -> Path:
    return job.absolute() / ("scratch/final_message.txt" if task_mode == "review" else "final_message.txt")


HERMES_HOME_NAME = "hermes-home"  # свой HERMES_HOME попытки: настройка, state.db с расходом


def _hermes_usage(job: Path) -> dict | None:
    """Расход текущей попытки из её state.db или None (нет базы, не читается, нет настройки)."""
    try:
        return spend_cap.store_usage(job / HERMES_HOME_NAME, spend_cap.settings())
    except spend_cap.SpendError:
        return None


class _HermesSpendGuard:
    """Надзор за деньгами: вызов возвращает причину остановки или None. state.db лежит там, где
    работает сам исполнитель, поэтому показания могут только расти: уменьшились или пропали
    после первого чтения — остановка и вся бронь (tampered). База молчит с самого старта дольше
    spend_cap.blind_seconds — тоже остановка. Замена файла — тоже. Правку или
    заморозку цифр внутри того же файла отсюда не видно: их ловит сверка с кабинетом."""

    def __init__(self, job: Path, model_id: str, limits: dict, clock=time.monotonic) -> None:
        self.job, self.model_id, self.clock = job, model_id, clock
        self.conf = {**spend_cap.settings(), "limits": limits}  # потолок и цены — свежие, пределы — запуска
        self.blind_s = spend_cap.blind_seconds(model_id, self.conf) - 2 * HERMES_SPEND_CHECK_S
        self.started = self.next_check = clock()
        self.peak: dict | None = None
        self.misses = 0
        self.file_id: tuple[int, int] | None = None
        self.tampered = False

    def observe(self) -> dict | None:
        usage = spend_cap.store_usage(self.job / HERMES_HOME_NAME, self.conf)
        if usage is None:
            self.misses += self.peak is not None
            if self.misses >= HERMES_MISSES:  # одно неудачное чтение — занятая база, не пропажа
                self.tampered = True
            return None
        self.misses = 0
        with contextlib.suppress(OSError):
            info = os.stat(self.job / HERMES_HOME_NAME / spend_cap.STORE_NAME)
            file_id = (info.st_dev, info.st_ino)
            self.file_id = self.file_id or file_id
            if file_id != self.file_id:  # Hermes свой файл не заменяет
                self.tampered = True
        if self.peak and (usage["usd"] < self.peak["usd"] or usage["calls"] < self.peak["calls"]):
            self.tampered = True
        else:
            self.peak = usage
        return usage

    def __call__(self) -> str | None:
        now = self.clock()
        if now < self.next_check:
            return None
        self.next_check = now + HERMES_SPEND_CHECK_S
        usage = self.observe()
        if self.tampered:
            return "spend_tampered"
        if usage is None:
            return "spend_unreadable" if self.peak is None and now - self.started > self.blind_s else None
        return "job_spend_cap" if spend_cap.over_job_cap(self.model_id, usage, self.conf) else None


def _bound_to_parent(argv: list[str]) -> list[str]:
    """Умер hw-run — ядро гасит и Hermes, иначе он тратил бы деньги без надзора. Сигнал ставится
    уже в ребёнке: погиб hw-run раньше — родитель другой, и программа не запускается."""
    check = '[ "$PPID" = "$1" ] || exit 125; shift; exec "$@"'
    return ["setpriv", "--pdeathsig", "KILL", "sh", "-c", check, "sh", str(os.getpid()), *argv]


_MARKED_START = """
import os, signal, sys
fd = int(sys.argv[1])
try:
    os.set_inheritable(fd, False)
    os.write(fd, b"1")
except OSError:
    sys.exit(125)
for name in (signal.SIGPIPE, signal.SIGXFSZ):
    signal.signal(name, signal.SIG_DFL)
try:
    os.execvp(sys.argv[2], sys.argv[2:])
except OSError as exc:
    os.write(fd, b"0")
    sys.exit(f"{sys.argv[2]}: {exc.strerror}")
"""


def _marked_start(argv: list[str], fd: int) -> list[str]:
    """Метка «запускаю Hermes» в канал раннера — после выдачи ключа, перед самим exec (issue #1139).
    Канал закрывает ядро при удачном exec: Hermes ни поставить, ни стереть метку через него не может.
    Метка не записалась — Hermes не запускается, поэтому её отсутствие значит «запуска не было». Не
    удался сам exec (программы нет, не исполняется) — обёртка дописывает к метке «0»."""
    at = argv.index("--") + 1  # граница hw-secrets run … -- программа
    return [*argv[:at], sys.executable, "-I", "-S", "-c", _MARKED_START, str(fd), *argv[at:]]


@contextlib.contextmanager
def _defer_sigint():
    """Ctrl+C внутри блока срабатывает на выходе из него: действие и запись о нём не разорвать.
    Вне главного потока KeyboardInterrupt не бывает — откладывать нечего."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pending: list[tuple] = []
    old = signal.signal(signal.SIGINT, lambda *args: pending.append(args))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, old)
        if pending and callable(old):
            old(*pending[0])


class _SpendWatch:
    """Надзор за деньгами своим потоком с первой секунды: git, доска и прочие дела раннера его не
    задерживают. Поток создаётся до Hermes (не создался — нет и запуска) и ждёт процесс из watch().
    Причина остановки — в reason; её же видит _supervise."""

    def __init__(self, guard) -> None:
        self.guard, self.proc, self.pid_start = guard, None, None
        self.reserved = False  # бронь этой попытки записана в журнал
        self.reason: str | None = None
        self.not_started = False  # правда только после finish(): процесс умер, метки старта нет
        read_end, write_end = os.pipe()
        self._mark, self.mark_fd = os.fdopen(read_end, "rb", buffering=0), os.fdopen(write_end, "wb", buffering=0)
        self._stop, self._ready = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, name="hermes-spend", daemon=True)
        self._thread.start()

    def watch(self, proc) -> None:
        self.proc = proc
        self.mark_fd.close()  # пишущий конец остался только у цепочки запуска
        try:
            self.pid_start = start_ticks(proc.pid)
        finally:
            self._ready.set()  # будить поток, только когда всё для остановки готово

    def _run(self) -> None:
        self._ready.wait()
        if self.proc is None:
            return  # запуск не состоялся
        while self.reason is None and self.proc.poll() is None:
            try:
                self.reason = self.guard()
            except Exception:  # надзор не должен умереть молча при живом Hermes
                self.reason = "spend_unreadable"
            if self.reason is not None:
                try:
                    _kill_group(self.proc, self.pid_start)
                finally:
                    self.proc.kill()  # группу не опознали — остановить хотя бы сам Hermes
            elif self._stop.wait(0.5):
                return

    def __call__(self) -> str | None:
        return self.reason

    def finish(self) -> str | None:
        with _defer_sigint():  # метка читается один раз: второе чтение приняло бы запуск за его отсутствие
            self._stop.set()
            self._ready.set()
            self._thread.join()
            self.mark_fd.close()
            if not self._mark.closed:
                os.set_blocking(self._mark.fileno(), False)
                # b"" — конец потока: пишущих нет, метки не было; b"10" — метка была, но exec не удался.
                # None — конец ещё у кого-то открыт: сомнение
                self.not_started = self.proc is not None and self._mark.read(2) in (b"", b"10")
                self._mark.close()
        return self.reason


def _hermes_settle(job_id: str, plan: dict, usage: dict | None, *, conf: dict, clean: bool, floor=None,
                   not_started: bool = False) -> dict:
    """Итог денег попытки: расход из state.db, без неё — вся бронь (spend_cap.final_cost). conf —
    настройка, с которой задание бронировали: правка roster посреди работы итог не занижает. Сбой
    журнала итог задания не меняет: бронь остаётся открытой и дальше занимает потолок.
    not_started — Hermes не запускался (_marked_start), показаний расхода нет: бронь возвращается."""
    not_started = not_started and usage is None and floor is None
    try:
        actual = Decimal("0") if not_started else spend_cap.final_cost(
            plan["resolved_model_id"], usage, conf, clean=clean)
        record = spend_cap.settle(job_id, actual, floor=floor)
    except spend_cap.SpendError as exc:
        print(f"hw-run warning: журнал расхода не записан: {exc}", file=sys.stderr)
        return {"note": "журнал расхода не записан"}
    if record is None:
        return {"note": "брони не было"}
    return {"charged": record["usd"], "reserved": record["reserved"],
            "source": "not_started" if not_started else "store" if actual is not None else "reservation"}


def _hermes_close(job_id: str, plan: dict, guard, watch, *, clean: bool) -> tuple[dict | None, dict]:
    """Последние показания остановленной попытки и итог её денег. Только после watch.finish()."""
    usage, peak = guard.observe(), guard.peak
    if guard.tampered or (usage is None and peak):
        usage = None  # показания уменьшились или пропали: вся бронь, но не меньше виденного
    return usage, _hermes_settle(job_id, plan, usage, conf=guard.conf, clean=clean, floor=peak and peak["usd"],
                                 not_started=watch.not_started and not guard.tampered)


def _hermes_abort(job_id: str, plan: dict, guard, watch) -> None:
    """Попытка оборвалась до общего итога: остановить Hermes и закрыть бронь здесь же. Не запускался —
    бронь возвращается; запускался — вся бронь, а если израсходовано больше, то по расходу. Итог уже
    записан — брони нет, и ничего не меняется."""
    if watch.proc is not None:
        _kill_group(watch.proc, watch.pid_start)
        with contextlib.suppress(Exception):
            watch.proc.kill()
            watch.proc.wait(timeout=10)
    watch.finish()
    if watch.proc is None:  # процесса не было — не было и расхода
        if watch.reserved:
            with contextlib.suppress(Exception):
                spend_cap.release(job_id)
        return
    with contextlib.suppress(Exception):  # исходную ошибку не заслонять
        usage, peak = guard.observe(), guard.peak
        seen = [spend_cap.final_cost(plan["resolved_model_id"], usage, guard.conf, clean=False) if usage else None,
                peak and peak["usd"]]
        _hermes_settle(job_id, plan, None, conf=guard.conf, clean=False,
                       floor=max((cost for cost in seen if cost is not None), default=None),
                       not_started=watch.not_started and not guard.tampered)


def hermes_key_reason(conf: dict | None = None) -> str | None:
    """Нет ключа платного API — понятная причина, замена идёт дальше (issue #1124). Проверка —
    имена из `hw-secrets names` по адресу настройки: значение ключа не читается и не
    печатается никогда. hw-secrets недоступен или не отвечает — тоже «нет ключа»."""
    try:
        conf = spend_cap.settings() if conf is None else conf
    except spend_cap.SpendError as exc:
        return str(exc)
    secrets = conf["secrets"]
    try:
        folder = hermes_key_folder(conf)
    except HwRunError as exc:
        return str(exc)
    argv = ["hw-secrets", "names", "--project", secrets["project"], "--env", secrets["env"],
            "--path", folder]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=45,
                              stdin=subprocess.DEVNULL, check=False, env=worker_env())
    except (OSError, subprocess.SubprocessError):
        return f"нет ключа {secrets['key']}: hw-secrets недоступен"
    if done.returncode != 0:
        return f"нет ключа {secrets['key']}: hw-secrets names завершился с кодом {done.returncode}"
    names = {line.split("\t")[-1].strip() for line in done.stdout.splitlines() if "\t" in line}
    if secrets["key"] not in names:
        return f"нет ключа {secrets['key']} в {secrets['project']}/{secrets['env']}{folder}"
    return None


def _hermes_money_reason(model_id: str) -> str | None:
    """Без сети: потолок месяца, журнал, цена или все ключи на паузе."""
    try:
        conf = spend_cap.settings()
        reason = spend_cap.would_refuse(model_id, conf)
        if reason is None:
            hermes_key_folder(conf)
    except (spend_cap.SpendError, HermesRefused) as exc:
        return str(exc)
    return reason


def _hermes_fallback_reason(plan: dict) -> str | None:
    """Предфильтр замены для кандидата hermes (issue #1124): нет цены, потолок месяца,
    повреждённый журнал или нет ключа — кандидат пропускается с причиной, идёт следующий."""
    if (refused := _HERMES_REFUSED.get()) is not None:
        return refused
    return _hermes_money_reason(plan["resolved_model_id"]) or hermes_key_reason()


def _hermes_stale_job(reserve: dict) -> Decimal | None:
    """Осиротевшая бронь: None — держать (раннер или группа процессов Hermes живы), иначе
    наименьшая сумма списания: расход из state.db с запасом. Меньше брони не спишется."""
    job = jobs_root() / reserve["job_id"]
    try:
        status = read_json(job / "status.json")
    except (OSError, ValueError, TypeError):
        status = None
    if isinstance(status, dict):
        # cancelled: отмену пишет другой процесс, а живой раннер свою бронь ещё только закроет
        if status.get("state") in ("starting", "running", "cancelled") and _runner_alive(status):
            return None
        pid = status.get("pid")
        if type(pid) is int and pid > 0 and (process_alive(pid, status.get("pid_start"), alive=pid_alive, ticks=start_ticks)
                                             or (not pid_alive(pid) and group_alive(pid))):
            return None
    usage = _hermes_usage(job)
    if usage is None:
        return Decimal("0")
    try:  # модель — из брони: имя в базе бывает датированным или чужим
        return spend_cap.final_cost(reserve["model"], usage, spend_cap.settings(), clean=False)
    except spend_cap.SpendError:  # модель брони уже убрана из настройки
        return usage["usd"]


def _hermes_job_env(job: Path, timeout_s: float | None, limits: dict) -> dict[str, str]:
    """Свой HERMES_HOME попытки и пустой HERMES_MANAGED_DIR: ~/.hermes и /etc/hermes не
    участвуют. Повтор идёт в той же папке задания, поэтому прежний HERMES_HOME отодвигается —
    иначе расход первой попытки посчитался бы дважды. Побочные платные запросы (заголовок, фоновый
    обзор, память) выключены; сжатие остаётся, его расход тоже в state.db."""
    home = job / HERMES_HOME_NAME
    if home.exists():
        home.rename(next(old for n in itertools.count(1)
                         if not (old := job / f"{HERMES_HOME_NAME}.{n}").exists()))
    managed = job / "hermes-managed"
    private_directory(home)
    private_directory(managed)
    config = {
        "model": {"context_length": limits["window_tokens"]},
        "agent": {"max_turns": limits["max_turns"]},
        "memory": {"memory_enabled": False, "user_profile_enabled": False, "nudge_interval": 0},
        "skills": {"creation_nudge_interval": 0, "project_discovery": False},
        "auxiliary": {"background_review": {"enabled": False}, "title_generation": {"enabled": False}},
        "curator": {"enabled": False},
        "security": {"tirith_enabled": False},  # сканер не установлен, предупреждение попадало в ответ
    }
    if timeout_s is not None and timeout_s > 0:
        config["agent"]["run_budget_seconds"] = int(timeout_s)
    write_json(home / "config.yaml", config)  # JSON — допустимый YAML, запись атомарная 0600
    return {"HERMES_HOME": str(home), "HERMES_MANAGED_DIR": str(managed)}


def _fmt_seconds(value: float) -> str:
    return f"{int(value)}s" if float(value).is_integer() else f"{value:g}s"


def _runtime_context_block(timeout_s: float | None, stall_timeout_s: float | None) -> str:
    """Короткий блок рантайм-контекста для воркера/ревьюера: реальный бюджет времени, маркер
    незаконченности (HW-INCOMPLETE — по нему hw-run продолжает исполнителя в том же сеансе)
    и канал ENV_PROBLEM."""
    parts: list[str] = []
    has_stall = stall_timeout_s is not None and stall_timeout_s > 0
    if timeout_s is not None:
        if has_stall:
            parts.append(
                f"Time budget: hard timeout {_fmt_seconds(timeout_s)}, "
                f"stall timeout {_fmt_seconds(stall_timeout_s)}."
            )
        else:
            parts.append(f"Time budget: hard timeout {_fmt_seconds(timeout_s)}.")
    elif has_stall:
        parts.append(f"Time budget: no hard timeout; stall timeout {_fmt_seconds(stall_timeout_s)}.")
    parts.append(
        "Incomplete finish: if you stop before the task is fully done, the first line of your "
        "final reply must be `HW-INCOMPLETE: <what is left>`."
    )
    parts.append(
        "Environment defects: if you hit a broken tool, missing binary, flaky harness, or unexpected "
        "environment wall, add a single line `ENV_PROBLEM: <short reason>` (no secrets or env values) "
        "to your final reply."
    )
    return "\n".join(parts) + "\n\n"


def _attach_runtime_context(preamble: str, timeout_s: float | None, stall_timeout_s: float | None) -> str:
    runtime_block = _runtime_context_block(timeout_s, stall_timeout_s)
    if preamble.endswith("---\n\n"):
        return preamble[:-len("---\n\n")] + runtime_block + "---\n\n"
    if preamble:
        return preamble + runtime_block
    return runtime_block + "---\n\n"


_ENV_PROBLEM_RE = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?ENV_PROBLEM(?:\*\*)?\s*:\s*(.+?)\s*$", re.IGNORECASE)
_ENV_FENCE_OPEN_RE = re.compile(
    r"^((?:[ \t]*>[ \t]?)*)(?:[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+)?[ \t]*(`{3,}|~{3,})(.*)$"
)
_ENV_JOURNAL_LOCK_WAIT_S = 2.0


def _strip_env_quotes(line: str, depth: int) -> str | None:
    rest = line
    for _ in range(depth):
        m = re.match(r"^[ \t]*>[ \t]?", rest)
        if not m:
            return None
        rest = rest[m.end():]
    return rest


def extract_env_problems(answer: str | None) -> list[str]:
    """Извлекает строки `ENV_PROBLEM: <причина>` вне fenced-блоков, очищает секреты по полному ответу."""
    if not answer or not isinstance(answer, str):
        return []
    scrubbed = hw_events.scrub_secrets(answer)
    out: list[str] = []
    seen: set[str] = set()
    fence_char = ""
    fence_len = 0
    fence_quote_depth = 0
    lines = scrubbed.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].rstrip("\r")
        if not fence_char:
            fm = _ENV_FENCE_OPEN_RE.match(line)
            if fm and not (fm.group(2)[0] == "`" and "`" in fm.group(3)):
                fence_quote_depth = fm.group(1).count(">")
                fence_char = fm.group(2)[0]
                fence_len = len(fm.group(2))
                i += 1
                continue
        else:
            stripped = _strip_env_quotes(line, fence_quote_depth) if fence_quote_depth > 0 else line
            if stripped is None:
                fence_char = ""
                fence_len = 0
                fence_quote_depth = 0
                continue  # re-process line after leaving blockquote
            if re.match(rf"^[ \t]*{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", stripped):
                fence_char = ""
                fence_len = 0
                fence_quote_depth = 0
            i += 1
            continue
        m = _ENV_PROBLEM_RE.match(line)
        i += 1
        if not m:
            continue
        cleaned = hw_events.scrub_secrets(m.group(1).strip()).replace("\n", " ").strip()
        if not cleaned:
            continue
        cleaned = cleaned[:300]
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
            if len(out) >= 10:
                break
    return out


def _record_env_problems(job: Path, result: dict, problems: list[str]) -> None:
    """Дописывает обнаруженные ENV_PROBLEM в append-only журнал env_problems.jsonl (fail-open, O_NOFOLLOW, 0600)."""
    if not problems:
        return
    try:
        journal_path = jobs_root().parent / "env_problems.jsonl"
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": round(time.time(), 3),
            "job_id": result.get("job_id") or job.name,
            "task_id": result.get("task_id"),
            "agent": result.get("agent"),
            "repo": result.get("repo"),
            "problems": problems,
        }
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(str(journal_path), flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            deadline = time.monotonic() + _ENV_JOURNAL_LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        return
                    time.sleep(0.05)
            try:
                view = memoryview(line)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        break
                    view = view[written:]
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    except OSError:
        pass


def plan_launch(
    plan: dict,
    prompt: str,
    *,
    school: str,
    task_mode: str,
    task_type: str,
    workdir: Path,
    timeout_s: float | None = None,
    stall_timeout_s: float = STALL_TIMEOUT_S,
    start_timeout_s: float = 30,
    slot_wait_s: float = SLOT_WAIT_S,
    task_id: str | None = None,
    owner: str | None = None,
    work_kind: str | None = None,
    prepared: tuple[str, list[str], list[str]] | None = None,
    kit: str = DEFAULT_KIT,
    kit_reason: str | None = None,
    review: tuple | None = None,
    admission: dict | None = None,
    advisor_source_vendor: str | None = None,
    claude_worker_reason: str | None = None,
    final_path: Path | None = None,
) -> dict:
    """Что получит исполнитель: единственная сборка запуска (`task --plan-only` печатает её и
    останавливается, подставляя <job-id> в путь ответа Codex). Читает файл скилла и конфиги MCP,
    ничего не пишет. Отказы те же, что до старта задания: преамбула вместе с задачей больше предела.

    argv — команда, промпт (преамбула + задача) последним аргументом (при запуске pi без
    HW_RUN_PI_ONESHOT промпт уходит в stdin, как и раньше); env_overlay — что hw-run ставит
    поверх базового окружения программы (HW_RUN_JOB_ID добавляет запуск); preamble и
    preamble_bytes — текст подхода и его размер в байтах; journal — поля квитанции request.json
    (repo — метка репозитория копии для хранилища оценок, из текста .git/config, без запуска git);
    review — объявление ревью задания (автор, риски, модель автора | None) или None: его поля
    (reviews_author, reviews_author_model, review_risk) лежат в journal — план их показывает.
    claude_worker_reason — причина воркера claude последнего резерва (ADR 0004): поле журнала
    claude_worker_reason. slot_wait_s — срок ожидания свободного слота аккаунта (план
    показывает его; время старта программы start_timeout_s к нему не относится)."""
    exe = plan["cli"]
    write = task_mode == "implementation"
    preamble, warnings, delivered = (prepared if prepared is not None
                                     else _prepare_launch(plan, prompt, school, task_mode, emit=False, kit=kit))
    # Квитанция: уровень и источник из уже собранного плана (resolve_plan / _task_plan);
    # пересчёт effort_choice — только если план без источника (синтетические тесты).
    if plan.get("effort_source") in ("explicit", "runner", "default"):
        level = plan["requested_effort"]
        effort_source = plan["effort_source"]
        effort_reason = plan.get("effort_reason")
        token = plan.get("native_effort_token")
        choice_warnings: list[str] = []
    else:
        choice = effort_choice(
            plan.get("choice_named", plan.get("human_effort")),
            plan.get("effort_reason_in", plan.get("effort_reason")),
            plan.get("efforts") or {},
            *(plan.get("effort_fallbacks") or ()),
            proposed=plan.get("effort_proposed"),
            adopt=bool(plan.get("effort_adopt")),
        )
        level = choice["level"]
        effort_source = choice["source"]
        effort_reason = choice["reason"]
        token = (plan.get("efforts") or {}).get(level) if level is not None else None
        choice_warnings = choice["warnings"]
    warnings = list(warnings)
    for note in choice_warnings:
        if note not in warnings:
            warnings.append(note)
    preamble = _attach_runtime_context(preamble, timeout_s, stall_timeout_s)
    full_prompt = preamble + worker_task_text(prompt, task_mode)  # граница ответа — только у правки
    # Предел — для задания с преамбулой; своя строка (127 байт) его не съедает: до 128 КиБ ещё 6 КБ.
    if len((preamble + prompt).encode("utf-8")) > MAX_FINAL_PROMPT_BYTES:
        raise HwRunError(f"prompt with the skill preamble is over {MAX_FINAL_PROMPT_BYTES} B")
    confinement = FULL_ACCESS if write else REVIEW_CONFINEMENT
    journal = {
        "agent": plan["agent"],
        **_substitution_fields(plan),
        "task_id": task_id,
        "owner": owner,
        "requested_model": plan["requested_model"],
        "model_key": plan["model_key"],
        "resolved_model_id": plan["resolved_model_id"],
        "requested_effort": level,
        "effort": level,  # alias of requested_effort for readers of the old format
        "effort_named": plan.get("human_effort"),
        "native_effort_token": token,
        "effort_source": effort_source,
        "effort_reason": effort_reason,
        "timeout_s": timeout_s,
        "stall_timeout_s": stall_timeout_s,
        "start_timeout_s": start_timeout_s,
        "slot_wait_s": slot_wait_s,
        "workdir": str(workdir),
        # метка репозитория для хранилища оценок (stats --repo): пишется, пока копия на месте,
        # и служит записи run и вердикту одним источником (#663, круг 4); git не запускается
        "repo": hw_scores.repo_name(workdir),
        "write": write,
        "task_mode": task_mode,
        "task_type": task_type,
        "work_kind": work_kind,
        "provider": plan.get("provider"),
        "quota": plan.get("quota"),  # квота аккаунта из roster — ключ слота (provider_slots.account_key)
        "school": school,
        "preset": school,  # прежнее имя школы до переходного периода: читатели старого формата
        "kit": kit,  # комплект запуска (#666): full — прежнее поведение, bare — сужение контекста
        "kit_reason": kit_reason,  # причина узкого комплекта рядом с ним (ADR 0001, круг 2 #666)
        "execution_contract": confinement,
        "confinement": confinement,
        "skills": [] if not preamble else delivered,
        "warnings": list(warnings),
        "skill_delivery": "prompt_preamble",
        "reviews_author": review[0] if review else None,
        "reviews_author_model": review[2] if review else None,
        **({"reviews_author_models": list(review[3])}
           if review and len(review) > 3 and review[3] and (
               len(review[3]) > 1 or (len(review) > 4 and review[4])) else {}),
        **({"reviews_author_switched": True} if review and len(review) > 4 and review[4] else {}),
        **({"reviews_author_entries": [[a, list(ms), sw] for a, ms, sw in review[5]]}
           if review and len(review) > 5 and review[5] and (
               len(review[5]) > 1 or any(a != review[0] for a, _, _ in review[5])) else {}),
        "review_risk": admission["risks"] if admission is not None else review[1] if review else [],
        **({"review_admission": admission} if admission is not None else {}),
        **({"advisor_source_vendor": advisor_source_vendor} if advisor_source_vendor is not None else {}),
        "claude_worker_reason": claude_worker_reason,  # почему воркер claude (ADR 0004), иначе None
        "prompt": prompt,  # the task as given; the skill preamble is in front of it in argv
    }
    hermes = {"hermes_limits": _hermes_limits()} if exe == "hermes" else {}
    argv = argv_for(plan, full_prompt, timeout_s, workspace=workdir, kit=kit, task_mode=task_mode, **hermes)
    if admission is not None or advisor_source_vendor is not None:
        bypass = {"pi": "--approve", "agy": "--dangerously-skip-permissions", "opencode2": "--auto"}.get(exe)
        if bypass in argv[:-1]:
            argv.remove(bypass)
    if exe == "codex":
        output = final_path if final_path is not None else _codex_final_path(jobs_root() / "<job-id>", task_mode)
        argv[-1:-1] = ["-o", str(output)]
    # Верхняя граница MCP (kit_mcp_servers) и её пересечение с настроенными в конфигах
    # серверами (#680); конфиги не прочитались — поле остаётся None, а не [].
    mcp_upper = kit_mcp_servers(exe, kit, task_mode)
    if "--no-mcp" in argv:  # итоговый флаг программы отключает MCP целиком (#703): [] и без секции mcp в таблице
        mcp_upper = []
    mcp_configured = None if mcp_upper is None else (
        [] if not mcp_upper else configured_mcp_servers(exe, task_mode, workdir))
    if mcp_configured is not None:
        mcp_configured = [name for name in mcp_upper if name in mcp_configured]
    for arg in argv:
        if "\0" in arg:
            raise HwRunError("argv contains NUL (\\0); cannot pass to subprocess")
    return {
        "argv": argv,
        **hermes,
        "env_overlay": dict(ADAPTER_ENV.get(exe, {})),
        "preamble": preamble,
        "preamble_bytes": len(preamble.encode("utf-8")),
        # план обещает только то, что комплект не отключает своими флагами (#666)
        "context_sources": [s for s in CONTEXT_SOURCES.get(exe, ())
                            if CONTEXT_DISABLE_FLAG.get(s) not in kit_argv(exe, kit)],
        # состав MCP (#667): серверы, которые допускают комплект (после его --exclude-tools)
        # и песочница ревью (MCP_ALLOW); None — комплект не сужает MCP, [] — ни одного.
        # Верхняя граница: без настройки на машине или при отказе scrub_mcp сервер не
        # подключится; что подключилось на деле, сверяет живой замер
        "mcp_servers": mcp_upper,
        # из них настроенные в конфигах, что читает запуск (#680); None — конфиги прочитать
        # не удалось, состав неизвестен
        "mcp_servers_configured": mcp_configured,
        "warnings": warnings,
        "journal": journal,
    }


# --- output parsing ---------------------------------------------------------------------------


def _json_lines(text: str) -> list[dict]:
    events = []
    # LF only: str.splitlines() also breaks on U+2028/U+2029, which are valid inside JSON
    # strings (pi json.md "Framing"), and would drop the event holding the answer.
    for raw in text.split("\n"):
        line = raw.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except (ValueError, RecursionError):
                continue
    return events


def _parse_pi(events: list[dict], _stderr: str) -> dict:
    # the answer is untrusted data (SEC-05): it is only echoed after scrubbing and clipping
    answer, model, thinking, stop = "", None, None, None
    observed_models: list[str] = []
    observed_providers: list[str] = []
    tools_used: dict[str, int] = {}
    for event in events:
        message = event.get("message") or {}
        if event.get("type") == "message_end" and message.get("role") == "assistant":
            answer = "".join(
                part.get("text", "")
                for part in message.get("content", [])
                if part.get("type") == "text"
            )
            model = message.get("model")  # proof belongs to the final message only
            thinking = message.get("thinkingLevel")
            stop = message.get("stopReason")
            if isinstance(model, str) and model and model not in observed_models:
                observed_models.append(model)
            provider = message.get("provider")
            if isinstance(provider, str) and provider and provider not in observed_providers:
                observed_providers.append(provider)
        elif event.get("type") == "tool_execution_start":
            name = event.get("toolName") or "?"
            tools_used[name] = tools_used.get(name, 0) + 1
    aborted = any(e.get("type") == "agent_settled" and e.get("aborted") for e in events)
    # json.md: a failed or aborted answer is only visible as the final message's stopReason.
    failed_stop = stop in ("error", "aborted")
    ended = any(e.get("type") == "agent_end" for e in events) and not aborted and not failed_stop
    complete = ended and bool(answer.strip())  # audit HWR-A01: agent_end alone is not an answer
    reason = f"stop_{stop}" if failed_stop else ("empty_answer" if ended and not complete else None)
    session = next((e.get("id") for e in events if e.get("type") == "session"), None)
    return {
        "answer": answer,
        "reported_model": model,
        "reported_thinking": thinking,
        "observed_models": observed_models,
        "observed_providers": observed_providers,
        "session_id": session,
        "complete": complete,
        "tools_used": tools_used,
        **({"reason": reason} if reason else {}),
    }


def _interrupt_opencode2(stdout: str, binary: str, env: dict, cwd: Path) -> str | None:
    """FAIL-06: stop this job's session in the shared `opencode serve --service` (implementation only:
    a review runs `--standalone`, its private server ends with the run). The id must be
    the ONE session every event of this run names: two different ids (a foreign one printed
    before ours) leave the service alone and only note it — never interrupt someone else."""
    sessions = set()
    for event in _json_lines(stdout):
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        for value in (event.get("sessionID"), part.get("sessionID")):
            if value is not None:  # a non-string id (object, list) is kept as unusable, not hashed
                sessions.add(value if isinstance(value, str) else repr(value))
    if len(sessions) > 1:
        return "opencode2 interrupt: ambiguous session id"
    session = next(iter(sessions), None)
    if not isinstance(session, str) or not re.fullmatch(r"ses_[A-Za-z0-9_-]+", session):
        return "opencode2 interrupt: session id unavailable"
    try:
        result = subprocess.run([binary, "api", "POST", f"/api/session/{session}/interrupt"],
                                env=env, cwd=cwd, capture_output=True, timeout=10, check=False)
        if result.returncode == 0 and json.loads(result.stdout).get("interrupted") is True:
            return None
    except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError):
        pass
    return "opencode2 interrupt: failed"




def _parse_opencode2(events: list[dict], _stderr: str) -> dict:
    texts, session, errored, finish = [], None, False, None
    for event in events:
        part = event.get("part") or {}
        session = session or event.get("sessionID") or part.get("sessionID")
        if event.get("type") == "text":
            texts.append(part.get("text") or event.get("text") or "")
            finish = None  # only a step_finish AFTER the last text says how the answer ended
        elif event.get("type") == "error":
            errored = True
        elif event.get("type") == "step_finish":
            finish = part.get("reason")
    # the answer is untrusted data (SEC-05): it is only echoed after scrubbing and clipping
    answer = "".join(texts)
    # opencode2 ends a tool step with step_finish(tool-calls) and then prints the final text
    # with no step_finish after it (read probe 25.10).
    # Model is not in run events; it is only visible via `session export` (smoke 25.10).
    last, earlier = hw_verdict.opencode_messages(events)  # hw-review splits them the same way
    return {
        "answer": answer,
        "last_message_answer": last,
        "earlier_messages": earlier,
        "reported_model": None,
        "session_id": session,
        "complete": bool(answer) and not errored and finish in (None, "stop"),
    }


def _parse_agy(events: list[dict], stderr: str) -> dict:
    body = events[-1] if events else {}
    # the answer is untrusted data (SEC-05): it is only echoed after scrubbing and clipping
    answer = (body.get("response") or "").strip()
    parsed = {
        "answer": answer,
        "reported_model": None,
        "session_id": body.get("conversation_id"),
        "complete": body.get("status") == "SUCCESS" and bool(answer),
    }
    actions = [
        str(item.get("action"))
        for item in body.get("denied_actions") or []
        if isinstance(item, dict) and item.get("action")
    ]
    denied = bool(PERMISSION_RE.search(stderr)) or bool(actions)
    if actions:
        parsed["denied_actions"] = actions
    if denied:
        # A reviewer may try a tool, get denied, fall back and still answer: keep that answer.
        parsed["notes"] = ["permission_denied"]
    if denied and not answer:
        parsed.update(complete=False, reason="permission_denied")
    elif AGY_TIMEOUT_MARK in stderr or (body.get("status") == "SUCCESS" and not answer):
        parsed.update(complete=False, reason="timeout_partial")
    return parsed


def _cursor_no_tools(events: list[dict]) -> bool:
    for event in events:
        used = event.get("tools_used")
        if event.get("type") == "tool_call" or (any(used.values()) if isinstance(used, dict) else used):
            return False
    return True


def _parse_cursor(events: list[dict], stderr: str) -> dict:
    """stream-json: the first event is system/init (runtime data: model display name, session),
    the last is the result. The model is read from init, never from what the answer says."""
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    body = next((e for e in reversed(events) if e.get("type") == "result"), {})
    # the answer is untrusted data (SEC-05): it is only echoed after scrubbing and clipping
    answer = body.get("result") or ""
    return {
        "answer": answer,
        "reported_model": init.get("model"),
        "session_id": body.get("session_id") or init.get("session_id"),
        "limit_no_tools": _cursor_no_tools(events),
        "complete": body.get("subtype") == "success" and body.get("is_error") is False and bool(answer),
    }


def _codex_stdout_with_fallback(stdout: str, final_path: Path) -> str:
    events = _json_lines(stdout)
    if any(e.get("type") == "item.completed" and isinstance(e.get("item"), dict)
           and e["item"].get("type") == "agent_message" and isinstance(e["item"].get("text"), str)
           and e["item"]["text"].strip() for e in events):
        return stdout
    for index, event in enumerate(events):
        if event.get("type") != "turn.completed":
            continue
        try:
            with _open_directory_without_links(final_path.parent) as dir_fd:
                data = read_regular_bytes(final_path.name, hw_scores.STDOUT_LIMIT_BYTES, dir_fd=dir_fd)
            answer = data.decode("utf-8")
        except (OSError, HwRunError, UnicodeError):
            break
        if answer.strip():
            events.insert(index, {"type": "item.completed", "item": {"type": "agent_message", "text": answer}})
            return "\n".join(json.dumps(e) for e in events)
        break
    return stdout


def _parse_codex(events: list[dict], _stderr: str) -> dict:
    answer, session, complete, failed = "", None, False, False
    model, effort = None, None
    for event in events:
        model = event.get("model") or model
        effort = event.get("effort") or event.get("model_reasoning_effort") or effort
        if event.get("type") == "thread.started":
            session = event.get("thread_id")
        elif event.get("type") == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                answer = item.get("text") if isinstance(item.get("text"), str) else ""
                complete = False
        elif event.get("type") == "turn.completed":
            complete = bool(answer.strip())
        elif event.get("type") in ("turn.failed", "error"):
            failed = True
    return {"answer": answer, "session_id": session, "reported_model": model,
            "reported_thinking": effort, "complete": complete and not failed}


def _parse_claude(events: list[dict], _stderr: str) -> dict:
    body = next((event for event in reversed(events) if event.get("type") == "result"), {})
    answer = body.get("result") if isinstance(body.get("result"), str) else ""
    usage = body.get("modelUsage")
    models = [m for m in usage if isinstance(m, str) and m] if isinstance(usage, dict) else []
    return {"answer": answer, "session_id": body.get("session_id"),
            "reported_model": models[0] if len(models) == 1 else None,
            "observed_models": models,
            "complete": body.get("is_error") is False and bool(answer.strip())}


PARSERS = {
    "codex": _parse_codex,
    "claude": _parse_claude,
    "pi": _parse_pi,
    "opencode2": _parse_opencode2,
    "agy": _parse_agy,
    "cursor-agent": _parse_cursor,
}


def _parse_hermes(stdout: str, _stderr: str) -> dict:
    """hermes chat -Q печатает только финальный ответ. Модель и сессию знает state.db: итог
    дописывает их после разбора."""
    answer = stdout.strip()
    return {"answer": answer, "reported_model": None, "session_id": None,
            "complete": bool(answer)}


def _terminal_cursor_error(events: list[dict]) -> dict | None:
    """Последнее событие cursor-agent, если оно сообщает об ошибке: error, результат с is_error
    или system/error. Инструменты и ответ события не читаются."""
    event = events[-1] if events else {}
    if (event.get("type") == "error" or (event.get("type") == "result" and event.get("is_error") is True)
            or (event.get("type") == "system" and event.get("subtype") == "error")):
        return event
    return None


def _monthly_evidence(stdout: str, stderr: str) -> str:
    """Cursor stderr or its terminal error event; never tools, answers or raw stdout."""
    event = _terminal_cursor_error(_json_lines(stdout))  # LF framing preserves U+2028 inside JSON strings.
    return stderr + ("\n" + json.dumps(event) if event else "")


def _error_channel(exe: str, events: list[dict], stderr: str) -> str:
    """Сообщения самой программы об ошибке: pi — stopReason=error и итог авто-повтора,
    opencode2 — события error, cursor-agent — терминальное событие, agy — последний ответ;
    плюс stderr. Инструменты, ответ и промпт не читаются."""
    def text(value) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, dict) and isinstance(value.get("message"), str):
            return value["message"]
        return "" if value is None else json.dumps(value, ensure_ascii=False)

    found = [stderr]
    if exe == "pi":
        for event in events:
            message = event.get("message")
            if event.get("type") == "auto_retry_end":
                found.append(text(event.get("finalError")))
            elif (event.get("type") == "message_end" and isinstance(message, dict)
                  and message.get("stopReason") == "error"):
                found.append(text(message.get("errorMessage")))
    elif exe == "opencode2":
        found += [text(event.get("error")) for event in events if event.get("type") == "error"]
    elif exe == "cursor-agent":
        terminal = _terminal_cursor_error(events)
        if terminal is not None:
            found.append(json.dumps(terminal, ensure_ascii=False))
    elif exe == "agy":
        body = events[-1] if events else {}
        found += [text(body.get(field)) for field in ("error", "error_message", "message")]
    return "\n".join(part for part in found if part)


def _pi_provider_evidence(events: list[dict]) -> str:
    """Признак лимита/входа/модели у pi: errorMessage и diagnostics любого события.

    В stdout pi лежат промпт, системный промпт, результаты инструментов (tool_execution_end,
    toolResult, turn_end.toolResults), записи сессии с файлами (entry_appended) и потоковый
    текст модели; слова «429», «quota», «401» оттуда превращали аварию в limit/auth. Отказ
    провайдера pi пишет в errorMessage — ответ ассистента (stopReason error) или служебное
    событие вроде compaction_end; Bedrock в pi 1.5.2 может оставить HTTP-код только в
    diagnostics[].details.status. Текст ответа (content) не читается, поэтому вычитать его
    из этих признаков не нужно: вычитание стирало отказ, текст которого совпал с текстом
    ответа («HTTP 429»)."""
    found = []
    for event in events:
        message = event.get("message")
        holders = [event, message] if isinstance(message, dict) else [event]
        for holder in holders:
            error = holder.get("errorMessage")
            if isinstance(error, str) and error:
                found.append(error)
            diagnostics = holder.get("diagnostics")
            for item in diagnostics if isinstance(diagnostics, list) else ():
                details = item.get("details") if isinstance(item, dict) else None
                status = details.get("status") if isinstance(details, dict) else None
                if isinstance(status, int) and not isinstance(status, bool):
                    found.append(f"HTTP {status}")
    return "\n".join(found)


CRASH_HEAD_RE = re.compile(
    r"(?:Uncaught |throw new )?(?:[A-Za-z_$][\w$]*\.)*"
    r"((?:[A-Za-z_$][\w$]*)?(?:Error|Exception))(?:\(\))?;?(?::|$)")
# Кадр стека V8 распознаёт одна функция — по форме строки: после пробелов «at », дальше
# «<имя> (путь:строка:столбец)» — путь до последней «(» перед концовкой — либо
# «путь:строка:столбец» до конца строки (путь может содержать пробелы); строка и столбец —
# только цифры, путь содержит «/», «\», «node:» или «file:». Строки без пути («at f (native)»,
# «at 00:00:00») и проза со скобками и временем («at s (1/2) (00:00:00)») кадром не считаются.
# Разбор линейный, без откатов.
CRASH_AT_PREFIX_RE = re.compile(r"\s+at ")
PATH_MARKS = ("/", "\\", "node:", "file:")
DIGITS = "0123456789"
THROW_ER_LINE = "throw er; // Unhandled 'error' event"


def _number_start(text: str, end: int) -> int:
    """Начало номера (только цифры, хотя бы одна) в конце text[:end]; -1, если номера нет."""
    start = len(text[:end].rstrip(DIGITS))
    return start if start < end else -1


def _has_path_mark(text: str) -> bool:
    return any(mark in text for mark in PATH_MARKS)


def _v8_frame_path(line: str) -> str | None:
    """Путь кадра стека V8 (форма — в комментарии выше) или None, если строка — не кадр."""
    prefix = CRASH_AT_PREFIX_RE.match(line)
    if prefix is None:
        return None
    body = line.rstrip()
    in_parens = body.endswith(")")
    column = _number_start(body, len(body) - 1 if in_parens else len(body))
    number = _number_start(body, column - 1) if column > 1 else -1
    if number < 1 or body[number - 1] != ":" or body[column - 1] != ":":
        return None
    colon = number - 1  # индекс ':' перед номером строки
    if in_parens:
        open_paren = body.rfind("(", prefix.end(), colon)
        if open_paren < 0:
            return None
        path = body[open_paren + 1:colon]
    else:
        path = body[prefix.end():colon]
    return path if _has_path_mark(path) else None


def _is_node_crash_banner(line: str) -> bool:
    """Заголовок аварии Node — «путь:строка» от начала строки — или строка из «^» под ним."""
    stripped = line.lstrip()
    if stripped.startswith("^"):
        return not stripped.strip("^")
    if line[:1].isspace():
        return False
    number = _number_start(line, len(line.rstrip()))
    return number > 1 and line[number - 1] == ":" and _has_path_mark(line[:number - 1])


def _evidence_without_crash_lines(evidence: str) -> str:
    """HTTP-коды не ищутся в строках аварии Node — кадрах стека и заголовке «путь:строка»:
    номер строки ≠ статус."""
    return "\n".join(line for line in evidence.splitlines()
                     if _v8_frame_path(line) is None and not _is_node_crash_banner(line))


def _limit_probe(text: str) -> bool:
    """Есть ли в тексте хоть один фрагмент, без которого LIMIT_RE не сработает."""
    low = text.lower()
    return ("429" in text or "quota" in low or "usage" in low
            or "rate" in low or "credit" in low)


def _auth_probe(text: str) -> bool:
    """Есть ли в тексте хоть один фрагмент, без которого AUTH_RE не сработает."""
    low = text.lower()
    return ("401" in text or "unauthor" in low or "login" in low
            or "not logged" in low)


def _runtime_crash_signature(stderr: str) -> str | None:
    """Имя класса ошибки, если stderr — авария рантайма; иначе None.

    Python: разбирается первый «Traceback (most recent call last):»; заголовок Traceback
    внутри заметки (add_note) новый разбор не начинает. Класс — первая строка без отступа
    после этого заголовка (примечания после неё, даже с видом Node-стека, класс не меняют).
    Node: строка «XxxError: …» или «XxxError» в конце строки (двоеточие необязательно:
    «AssertionError» без текста, «throw new Error()»), за которой сразу идёт кадр стека
    с путём; или отдельная строка «throw er; // Unhandled 'error' event».
    Текст сообщения не возвращается. Срезов строк нет: регулярки линейные."""
    lines = stderr.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("Traceback (most recent call last):")]
    if starts:
        for line in lines[starts[0] + 1:]:
            if line[:1].isspace():
                continue
            if line.startswith("Traceback (most recent call last):"):
                continue  # заголовок в заметке — не новый разбор
            head = CRASH_HEAD_RE.match(line)
            return head.group(1) if head else "unknown"
        return "unknown"
    for index, line in enumerate(lines[:-1]):
        head = CRASH_HEAD_RE.match(line)
        if head and _v8_frame_path(lines[index + 1]) is not None:
            return head.group(1)
    if any(line.strip() == THROW_ER_LINE for line in lines):
        return "unknown"
    return None


def classify(exe: str, rc: int, stdout: str, stderr: str, kill_reason: str | None, *,
             provider: str | None = "cursor") -> dict:
    events = _json_lines(stdout)  # один разбор потока: и для ответа, и для сообщений об ошибке
    if exe == "hermes":
        # не JSON-события, а финальный текст
        parsed = _parse_hermes(stdout, stderr)
        if rc != 0 and parsed["answer"]:
            # Отказ провайдера Hermes печатает как ответ (проба 23.12: «Billing or credits
            # exhausted: HTTP 429…», код 1) — первая строка идёт в канал ошибок.
            stderr += "\n" + parsed["answer"].splitlines()[0]
    else:
        try:
            parsed = PARSERS[exe](events, stderr)
        except (AttributeError, TypeError, KeyError, ValueError, IndexError, RecursionError) as exc:
            # An event of unexpected shape is a failed job with its cause, never a traceback that
            # leaves no result.json (audit HWR-A02). stdout.txt keeps the raw output.
            parsed = {
                "answer": "",
                "complete": False,
                "reason": "protocol_error",
                "protocol_error": f"{type(exc).__name__}: {exc}"[:200],
            }
    if exe == "pi":
        # Признаки провайдера — errorMessage и diagnostics событий; текста ответа там нет по
        # построению, ответ не вычитается (см. _pi_provider_evidence).
        evidence = _pi_provider_evidence(events)
    else:
        # The answer may say "quota" or "429" itself; only the rest of the output is evidence.
        evidence = stdout
        if parsed["answer"]:
            for form in (parsed["answer"], json.dumps(parsed["answer"], ensure_ascii=False)[1:-1]):
                evidence = evidence.replace(form, "")
    # Перевод строки между потоками — только pi: иначе «retry attempt 1:» и «429» склеиваются
    # в координату. У остальных программ склейка как в main («closing»+«429» остаётся словом).
    evidence = stderr + ("\n" + evidence if exe == "pi" else evidence)
    # Строки аварии Node (кадры стека, заголовок «путь:строка») — не HTTP-коды.
    limit_auth_evidence = _evidence_without_crash_lines(evidence)
    service = _monthly_evidence(stdout, stderr) if exe == "cursor-agent" and provider == "cursor" else ""
    reset = monthly_limit_date(rc, parsed["answer"], service, hw_limits.now().date())
    monthly = {"limit_reset_date": reset.isoformat()} if reset else {}
    if rc != 0 and not parsed["answer"] and MONTHLY_LIMIT_RE.search(service) and reset is None:
        monthly["limit_date_invalid"] = True
    # Дешёвый зонд до lookbehind-регулярок: на мегабайте шума без «429»/«401»…
    # они иначе тратят сотни мс (линейно, но близко к порогу ReDoS-теста).
    limit_hit = reset or (_limit_probe(limit_auth_evidence) and LIMIT_RE.search(limit_auth_evidence))
    auth_hit = _auth_probe(limit_auth_evidence) and AUTH_RE.search(limit_auth_evidence)
    if kill_reason:
        reason = kill_reason
    elif parsed["complete"] and rc == 0:
        reason = None
    elif exe == "cursor-agent" and TRUST_RE.search(evidence):
        reason = "workspace_untrusted"
    elif limit_hit:
        # Правка вычитанием (main): из прежнего класса limit вычитается предел частоты. Всё, что
        # следует из reason == "limit" (автоотметка, блок, замена агента), его не касается.
        # Признак ищется в канале ошибок программы (_error_channel), а не в сыром выводе:
        # слова «quota»/«429» из вывода инструментов решает лишь LIMIT_RE выше (гейт limit_hit —
        # ветка #600 по limit_auth_evidence, кадры аварии Node исключены).
        channel = _error_channel(exe, events, stderr)
        reason = "rate_limited" if RATE_LIMIT_RE.search(channel) and not QUOTA_RE.search(channel) else "limit"
        if reason == "rate_limited" and RATE_LIMIT_CODE_1302_RE.search(channel):
            monthly["rate_limit_code"] = "1302"
        if reason == "limit" and not monthly and exe != "hermes":  # у hermes отдыхает папка ключа, не модель
            # 1308 и аналоги: момент сброса в канале ошибки (Cursor monthly — выше, отдельно).
            # Штамп без пояса — UTC+8 (пекинское время z.ai/BigModel).
            provider_reset = quota_reset_at(channel, hw_limits.now())
            if provider_reset is not None:
                monthly = {"limit_reset_date": provider_reset.date().isoformat(),
                           "limit_reset_at": provider_reset.isoformat()}
    elif auth_hit:
        reason = "auth"
    elif MODEL_RE.search(evidence):
        reason = "model"
    else:
        reason = parsed.get("reason") or ("exit_nonzero" if rc != 0 else "incomplete")
    crash = {}
    if reason == "exit_nonzero":
        sig = _runtime_crash_signature(stderr)
        if sig is not None:
            reason = "runtime_crash"
            crash["crash_signature"] = hw_events.scrub_secrets(sig)
    return {**parsed, **monthly, **crash, "status": "ok" if reason is None else "failed", "reason": reason}


def redact_secrets(text: str) -> str:
    """Очистка текста от секретов для промпта повтора: та же функция redact, что чистит
    stderr и поля вердикта в плагине (hw_run_view), второй копии правил нет."""
    try:
        return hw_run_view().redact(text)
    except CleanerUnavailable:
        raise
    except Exception as exc:
        path = WRAP_VIEW
        raise CleanerUnavailable(f"очиститель секретов недоступен: {path}: {type(exc).__name__}; автоповтор отменён") from exc


def premature_max_s() -> float:
    """Вспомогательный порог «мало времени»: отказ быстрее него — пустой финал. Живые
    случаи 135 и 193 с ловятся; длинная честная работа решается координатором.
    Переопределяется переменной HW_RUN_PREMATURE_MAX_S."""
    raw = os.environ.get("HW_RUN_PREMATURE_MAX_S")
    if not raw:
        return PREMATURE_MAX_S_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        return PREMATURE_MAX_S_DEFAULT
    return value if value >= 0 else PREMATURE_MAX_S_DEFAULT


def _git_read(cwd: Path, *args: str, timeout_s: float = 10.0) -> str | None:
    """Read-only git в рабочей папке, None при отказе git (детектор выключается, задание
    не ломается). После запуска агента папка недоверенная: fsmonitor, хуки, textconv и
    внешний диф выключены — их вызовы исполняют чужой код (как у сторожа _tree_fingerprint)."""
    # --no-replace-objects: replacement refs (git replace) подменили бы содержимое коммита,
    # снятого до запуска, — снимок и объявление проверки читаются мимо них.
    if args and args[0] == "diff":
        # сразу после «diff»: дописанные в конец после «--» git читал бы как пути
        args = ("diff", "--no-textconv", "--no-ext-diff", *args[1:])
    argv = ["git", "-C", str(cwd), "--no-optional-locks", "--no-replace-objects",
            "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args]
    try:
        out = subprocess.run(argv, capture_output=True, encoding="utf-8", errors="replace",
                             timeout=timeout_s, stdin=subprocess.DEVNULL, check=False, env=worker_env())
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _head_info(cwd: Path) -> tuple[str | None, str | None]:
    """HEAD и ветка рабочей папки для журнала задания (аудит П7). Это наблюдение, а не
    детектор: возврат 1 Codex — один вызов git вместо двух, таймаут 2 с на работу git
    после запуска процесса; вызывается только в потоке _HeadShot; отказ git или неожиданный вывод даёт (None, None)
    и исход не меняет."""
    try:
        out = _git_read(cwd, "rev-parse", "HEAD", "--abbrev-ref", "HEAD", timeout_s=2.0)
    except Exception:  # noqa: BLE001 — сбой журнала задания исход не меняет
        return None, None
    lines = [line.strip() for line in (out or "").splitlines() if line.strip()]
    if not lines:
        return None, None
    branch = lines[1] if len(lines) > 1 and lines[1] != "HEAD" else None
    return lines[0], branch


class _HeadShot:
    """Снимок HEAD/ветки в потоке-демоне (возврат 2 Codex): git стартует вместе с
    заданием, и путь запуска не ждёт git — только запуск потока. Финализация ждёт
    снимок не дольше value(timeout_s=2.5): она и так синхронно читает git. Второго писателя
    журнала нет — вариант без гонки записей: status/result.json пишет только главный
    поток раннера, фоновый поток лишь кладёт ответ в память. Финализация ждёт
    снимок не дольше value(timeout_s); сам поток не ограничен (таймаут git 2 с — после
    запуска процесса); ответа нет и к моменту чтения — поля пустые."""

    def __init__(self, cwd: Path) -> None:
        self._value: tuple[str | None, str | None] | None = None
        try:  # поток не завёлся — поля пустые, запуск и финализация идут (возврат 3 Codex)
            thread = threading.Thread(target=self._shoot, args=(cwd,),
                                      name="hw-run-head-shot", daemon=True)
            thread.start()
        except Exception:  # noqa: BLE001 — сбой журнала задания исход не меняет
            thread = None
        self._thread = thread

    def _shoot(self, cwd: Path) -> None:
        self._value = _head_info(cwd)  # отказ git — (None, None): наблюдение исход не меняет

    def peek(self) -> tuple[str | None, str | None]:
        """Ответ без ожидания: (None, None), пока поток не ответил (чтение ссылки атомично)."""
        return self._value or (None, None)

    def value(self, timeout_s: float = 2.5) -> tuple[str | None, str | None]:
        """Ответ к финализации: ждём поток не дольше timeout_s (сам поток не ограничен:
        таймаут git 2 с считается после запуска процесса); затем peek(): ответ, если он уже
        есть к моменту чтения, иначе (None, None); поток-демон доживает сам и ничего не пишет."""
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
        return self.peek()

    def start_fields(self, sha_before: str | None, wait: bool = False) -> tuple[str | None, str | None]:
        """head_start и ветка без гонки со стартом (возврат 3 Codex): SHA — из
        синхронного чтения ДО старта (limit_head_before, оно и так было), ветка из
        потока — только если поток видел тот же SHA; иначе ветка None (HEAD мог
        смениться уже после старта, и такой снимок не про начало)."""
        start = (sha_before or "").strip() or None
        sha, branch = self.value() if wait else self.peek()
        return start, (branch if start is not None and sha == start else None)


def _journal_label() -> str | None:
    """Метка плагина (--label) для журнала задания (аудит П7, возврат 1 Codex): метка —
    НЕ задача, чтобы две сессии с одной меткой шли одновременно; пишется полем label
    в status/result как наблюдение. Тот же формат, что у метки плагина и task-id;
    чужой формат или отсутствие — None, в журнал ничего не попадает."""
    value = os.environ.get("HW_RUN_LABEL") or ""
    return value if TASK_ID_RE.fullmatch(value) else None


def _git_snapshot(cwd: Path, *, include_tests: bool = False) -> dict | None:
    """Снимок HEAD и содержимого грязных путей; при ошибке git детектор выключен.
    Тестовые пути — только с include_tests (пометки после задания, #1373)."""
    head = _git_read(cwd, "rev-parse", "HEAD")
    dirty = _dirty_hashes(cwd, include_tests=include_tests)
    if head is None or dirty is None:
        return None
    return {"head": head.strip(), "dirty": dirty}


def _dirty_hashes(cwd: Path, *, include_tests: bool = False) -> dict[str, str | None] | None:
    """Содержимое изменённых и неотслеживаемых файлов, без тестов; с include_tests —
    и тесты (пометки после задания сравнивают и их, детектор пустого завершения — нет)."""
    tracked = _git_read(cwd, "diff", "HEAD", "--name-only", "--no-renames", "-z")
    untracked = _git_read(cwd, "ls-files", "-o", "--exclude-standard", "-z")
    if tracked is None or untracked is None:
        return None
    hashes = {}
    for path in (tracked + untracked).split("\0"):
        if path and (include_tests or not _is_test_path(path)):
            if not (cwd / path).exists():
                hashes[path] = None
            else:
                digest = _git_read(cwd, "hash-object", "--no-filters", "--", path)
                if digest is None:
                    return None
                hashes[path] = digest.strip()
    return hashes


def _is_test_path(path: str) -> bool:
    """Файл теста по списку PREMATURE_TEST_*: parts `tests`, имя `test_*` или `*_test.*`."""
    parts = path.replace("\\", "/").lstrip("./").split("/")
    name = parts[-1]
    return any(part in PREMATURE_TEST_PARTS for part in parts[:-1]) or bool(PREMATURE_TEST_NAME_RE.match(name))


# --- Пометки после задания-правки (#1373): удалённые тесты и похожие на секрет строки ---

MARKS_FILE_MAX_BYTES = 1 << 20        # файл правки больше — «слишком большой diff»
MARKS_TOTAL_MAX_CHARS = 8 << 20       # снимок содержимого до запуска; больше — то же
MARKS_FILE_MAX_LINES = 5000           # строк на сравнение; больше — то же
MARKS_MAX_PATHS = 500                 # изменённых путей; больше — то же
MARKS_MAX_ITEMS = 50                  # пометок в итоге, дальше обрезка с флагом

_SKIP_NAMES = frozenset({
    "pytest.skip", "pytest.xfail", "pytest.importorskip", "pytest.skip.Exception", "pytest.xfail.Exception",
    "pytest.mark.skip", "pytest.mark.skipif", "pytest.mark.xfail",
    "unittest.skip", "unittest.skipIf", "unittest.skipUnless", "unittest.expectedFailure", "unittest.SkipTest",
    "self.skipTest", "cls.skipTest"})


def _secret_patterns():
    """Образцы секретов — один источник .github/checks/no_secrets.py: модуль образцов
    импортируется без запуска самого сканера (установленный hw-run ищет его от REPO_ROOT,
    в папке выпуска он есть — INCLUDE в .github/repo-split.conf). Нет файла или битый
    модуль — None: пометка честно «не проверено», список во второе место не копируется."""
    import importlib.util
    path = REPO_ROOT / ".github" / "checks" / "no_secrets.py"
    try:
        spec = importlib.util.spec_from_file_location("_hw_no_secrets", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return tuple(module.PREFIX_PATTERNS), tuple(module.KEY_PATTERNS), module.CONTEXT_RE
    except Exception:  # noqa: BLE001 — источник образцов недоступен: пометка, не задание
        return None


def _read_text_limited(path: Path, limit: int) -> tuple[str | None, str | None]:
    """Текст файла до limit байт: (текст, None) либо (None, причина) — «слишком большой
    diff» или «файл не читается». Декодирование с заменой: бинарный файл не роняет
    пометку, текстовых строк в нём просто нет. Ссылка и не файл — пусто: по ссылке не
    читаем (чужой файл вне папки), а открытие FIFO повисло бы."""
    if path.is_symlink() or not path.is_file():
        return "", None
    try:
        with open(path, "rb") as stream:
            data = stream.read(limit + 1)
    except OSError:
        return None, "файл не читается"
    if len(data) > limit:
        return None, "слишком большой diff"
    return data.decode("utf-8", errors="replace"), None


def _repo_root(cwd: Path) -> Path | None:
    """Корень рабочей копии: git отдаёт пути то от корня, то от папки задания; сравнение ведём
    от корня, иначе из подпапки правка теряется. Сбой git — None."""
    top = _git_read(cwd, "rev-parse", "--show-toplevel")
    return Path(top.removesuffix("\n")) if top and top.strip() else None


def _marks_before(cwd: Path) -> dict | None:
    """Снимок для пометок после задания: HEAD и содержимое изменённых и неотслеживаемых
    файлов НА СТАРТЕ, включая тесты (механизм тот же, что у детектора пустого
    завершения, — тот снимок тесты не видит). Сбой git — None; потолок размера —
    причина в why. То, что лежало до старта, заданию потом не приписывается."""
    cwd = _repo_root(cwd)
    snapshot = _git_snapshot(cwd, include_tests=True) if cwd is not None else None
    if snapshot is None:
        return None
    files: dict[str, str | None] = {}
    unread: dict[str, tuple[str, str]] = {}  # не прочитан на старте: хэш и причина
    total = 0
    for path, digest in snapshot["dirty"].items():
        if digest is None or not (cwd / path).exists():  # удалён до старта или исчез между ls-files и снимком
            files[path] = None
            continue
        text, why = _read_text_limited(cwd / path, MARKS_FILE_MAX_BYTES)
        if why is not None:
            unread[path] = (digest, why)
            continue
        total += len(text)
        if total > MARKS_TOTAL_MAX_CHARS:
            return {"why": "слишком большой diff"}
        files[path] = text
    return {"head": snapshot["head"], "root": str(cwd), "files": files, "unread": unread}


def _ls_tree_sizes(raw: str) -> dict[str, int]:
    """Пути и размеры блобов из `git ls-tree -r -l -z` (одно чтение на всё дерево старта):
    путь → размер в байтах; не-блоб («-») — 0."""
    sizes: dict[str, int] = {}
    for entry in raw.split("\0"):
        if not entry:
            continue
        meta, tab, path = entry.partition("\t")
        parts = meta.split()
        if tab and path and len(parts) >= 4:
            sizes[path] = int(parts[-1]) if parts[-1].isdigit() else 0
    return sizes


def _test_map(text: str | None) -> dict[tuple[str, str, int], dict]:
    """Функции тестов файла (имя на `test`, как собирают pytest и unittest): (класс, имя, номер
    повтора) → {def_line, skip, skip_line}. Skip берётся с самой функции, её класса или модуля.
    Неразбираемый файл — SyntaxError."""
    tree = ast.parse(text or "")
    names = {}  # имя в файле → полное имя: import pytest as pt, from unittest import SkipTest
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update({item.asname: item.name for item in node.names if item.asname})
        elif isinstance(node, ast.ImportFrom):
            names.update({item.asname or item.name: f"{node.module}.{item.name}" for item in node.names})
    aliases: set[str] = set()  # имена, которым в модуле присвоен маркер

    def skip_line(nodes) -> int | None:
        for top in nodes:
            for node in ast.walk(top):
                if not isinstance(node, (ast.Name, ast.Attribute)):
                    continue
                root, dot, rest = ast.unparse(node).partition(".")
                if root in aliases and not dot or names.get(root, root) + dot + rest in _SKIP_NAMES:
                    return node.lineno
        return None

    def assigned(node) -> list[str]:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        return [target.id for target in targets if isinstance(target, ast.Name)]

    def flat(body):
        """Операторы тела вместе с ветками if/try/with/for, без входа в функции и классы."""
        for node in body:
            yield node
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                for field in ("body", "orelse", "finalbody"):
                    yield from flat(getattr(node, field, None) or [])
                for part in [*getattr(node, "handlers", []), *getattr(node, "cases", [])]:
                    yield from flat(part.body)

    def acts(nodes) -> list:
        """Вызовы и raise: упоминание маркера без них тест не пропускает."""
        return [node.func if isinstance(node, ast.Call) else node for node in nodes
                if isinstance(node, (ast.Call, ast.Raise))]

    def own(body) -> list:
        """Что в теле модуля или класса пропускает все его тесты: pytestmark, вызов или raise."""
        found = []
        for node in flat(body):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                found += [node] if "pytestmark" in assigned(node) else \
                    [] if skip_line([node]) is None else \
                    [call for call in acts(ast.walk(node)) if ast.unparse(call).endswith("importorskip")]
            elif isinstance(node, (ast.Expr, ast.Raise)):
                found += [node] if "pytestmark" in ast.unparse(node) else acts(ast.walk(node))
        return found

    for node in flat(tree.body):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None and skip_line([node.value]):
            aliases.update(assigned(node))

    out: dict[tuple[str, str, int], dict] = {}
    repeats: Counter = Counter()

    def visit(body, owner: str, outer: int | None) -> None:
        for node in flat(body):
            if isinstance(node, ast.ClassDef):
                visit(node.body, node.name, skip_line([*node.decorator_list, *own(node.body)]) or outer)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                inner = acts(part for stmt in node.body for part in ast.walk(stmt))
                line = skip_line([*node.decorator_list, *inner]) or outer
                out[owner, node.name, repeats[owner, node.name]] = {
                    "def_line": node.lineno, "skip": line is not None, "skip_line": line}
                repeats[owner, node.name] += 1

    visit(tree.body, "", skip_line(own(tree.body)))
    return out


def _test_items(changed: dict[str, tuple[str | None, str | None]], unchecked: list[str]) -> list[dict]:
    """Пометки о тестах. Тест, пропавший из одного места, ищет себе пару среди ПОЯВИВШИХСЯ в
    правке с тем же именем, один к одному: пара — перенос (skip сравнивается с исходным местом),
    без пары — удаление. Одноимённый тест, который и раньше был в другом файле, парой не служит.
    Неразбираемый файл уходит в unchecked и остальным не мешает."""
    maps = {}
    for path, (start, end) in changed.items():
        if _is_test_path(path):
            try:
                maps[path] = (_test_map(start), _test_map(end)) if path.endswith(".py") else ({}, {})
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                unchecked.append(f"файл теста не разбирается: {path}")
    fresh: dict[str, list[tuple[str, dict]]] = {}
    pairs: list[tuple[dict, str, dict]] = []  # (было, путь в конце, стало)
    for path, (was, now) in maps.items():
        for key, info in now.items():
            if key in was:
                pairs.append((was[key], path, info))
            else:
                fresh.setdefault(key[1], []).append((path, info))
    items: list[dict] = []
    for path, (was, now) in maps.items():
        gone = []
        for key, info in was.items():
            if key in now:
                continue
            if fresh.get(key[1]):
                pairs.append((info, *fresh[key[1]].pop(0)))
            else:
                gone.append(info["def_line"])
        start, end = changed[path]
        if end is None and start is not None:
            if gone or not was:
                items.append({"path": path, "line": None, "kind": "test_file_deleted"})
        else:
            items += [{"path": path, "line": line, "kind": "test_removed"} for line in gone]
    items += [{"path": path, "line": now["skip_line"], "kind": "test_skip"}
              for was, path, now in pairs if now["skip"] and not was["skip"]]
    return items


def _added_lines(start: str | None, end: str) -> tuple[list[tuple[int, str]], str | None]:
    """Добавленные строки правки (номер — в файле после задания); новый файл — все его
    строки. difflib по строкам, и строка, что уже лежала в файле до правки (переставленная
    местами), добавленной не считается: лежавшее до старта заданию не приписывается;
    больше MARKS_FILE_MAX_LINES — «слишком большой diff»."""
    import difflib
    new_lines = end.splitlines()
    if start is None:
        return list(enumerate(new_lines, 1)), None
    old_lines = start.splitlines()
    if max(len(old_lines), len(new_lines)) > MARKS_FILE_MAX_LINES:
        return [], "слишком большой diff"
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    existed = set(old_lines)
    added = [(j + 1, new_lines[j])
             for tag, _i1, _i2, j1, j2 in matcher.get_opcodes()
             if tag in ("insert", "replace") for j in range(j1, j2)
             if new_lines[j] not in existed]
    return added, None


def _task_marks(before: dict | None, cwd: Path) -> dict | None:
    """Пометки после задания-правки (#1373): удалён тестовый файл, из него пропали
    функции тестов, тест получил skip/xfail, в добавленных строках есть похожее на
    секрет по образцам no_secrets. Сравнение — со снимком на старте, включая
    незакоммиченное и новые файлы; то, что лежало до старта, заданию не приписывается.
    Перенос или переименование теста в другой файл той же правки удалением не
    считается: имя живо в конце. Исход задания и код выхода не меняются никогда; сбой
    самой проверки (git, нечитаемый файл, слишком большой diff) — честное not_checked
    с причиной. Найденное значение не пишется и не печатается: в пометке только путь,
    номер строки и вид образца."""
    if before is None:
        return {"status": "not_checked", "why": "нет снимка до запуска (git)"}
    if before.get("why"):
        return {"status": "not_checked", "why": before["why"]}
    # корень запомнен до запуска: исполнитель мог создать свой .git или сменить worktree
    root = _repo_root(cwd)
    if root is None or str(root) != before["root"]:
        return {"status": "not_checked", "why": "git после задания" if root is None else "корень репозитория сменился"}
    cwd = Path(before["root"])
    head = _git_read(cwd, "rev-parse", "HEAD")
    dirty = _dirty_hashes(cwd, include_tests=True)
    if head is None or dirty is None:
        return {"status": "not_checked", "why": "git после задания"}
    head = head.strip()
    committed = ""
    if head != before["head"]:
        committed = _git_read(cwd, "diff", "--name-only", "--no-renames", "-z", before["head"], head)
        if committed is None:
            return {"status": "not_checked", "why": "git после задания"}
    tree = _git_read(cwd, "ls-tree", "-r", "-l", "-z", before["head"])
    if tree is None:
        return {"status": "not_checked", "why": "git после задания"}
    sizes = _ls_tree_sizes(tree)
    candidates = {path for path in committed.split("\0") if path}
    candidates.update(before["files"])
    candidates.update(dirty)
    if len(candidates) > MARKS_MAX_PATHS:
        return {"status": "not_checked", "why": "слишком большой diff"}
    changed: dict[str, tuple[str | None, str | None]] = {}
    unchecked: list[str] = []  # один непроверенный файл не отменяет проверку остальных
    for path in sorted(candidates):
        if path in before["unread"]:
            digest, why = before["unread"][path]
            if dirty.get(path) != digest:  # не тронут заданием — и проверять нечего
                unchecked.append(f"{why}: {path}")
            continue
        if path in before["files"]:
            start = before["files"][path]  # грязный на старте: с содержимым на старте
        elif path in sizes:
            if sizes[path] > MARKS_FILE_MAX_BYTES:
                unchecked.append(f"слишком большой diff: {path}")
                continue
            blob = _git_read(cwd, "show", f"{before['head']}:{path}")
            if blob is None:
                unchecked.append(f"git после задания: {path}")
                continue
            start = blob
        else:
            start = None  # файла на старте не было
        if (cwd / path).exists():
            end, why = _read_text_limited(cwd / path, MARKS_FILE_MAX_BYTES)
            if why is not None:
                unchecked.append(f"{why}: {path}")
                continue
        else:
            end = None  # удалён (в дереве, в коммитах или сразу)
        if start != end:
            changed[path] = (start, end)
    items = _test_items(changed, unchecked)
    # секреты: добавленные строки правки против образцов no_secrets
    patterns = _secret_patterns()
    if patterns is None:
        unchecked.append("нет образцов секретов (no_secrets)")
    prefixes, keys, context = patterns or ((), (), re.compile(r"(?!)"))
    seen: set[tuple[str, int, str]] = set()
    for path, (start, end) in changed.items():
        if end is None:
            continue  # удалённый файл добавленных строк не имеет
        added, why = _added_lines(start, end)
        if why is not None:
            unchecked.append(f"{why}: {path}")
        for no, line in added:
            for kind, hit in (("secret_prefix", any(p in line for p in prefixes)),
                              ("secret_key", any(k in line for k in keys)),
                              ("secret_context", context.search(line) is not None)):
                if hit and (path, no, kind) not in seen:
                    seen.add((path, no, kind))
                    items.append({"path": path, "line": no, "kind": kind})
    why = {"why": "; ".join(unchecked[:5]) + (f"; ещё {len(unchecked) - 5}" if len(unchecked) > 5 else "")} \
        if unchecked else {}
    if not items:
        return {"status": "not_checked", **why} if why else None  # обычная правка — пометок нет
    return {"status": "hits", "items": items[:MARKS_MAX_ITEMS], **why,
            **({"truncated": True} if len(items) > MARKS_MAX_ITEMS else {})}


def _is_school_doc_path(path: str) -> bool:
    """Документ подхода matt: docs/adr/, CONTEXT.md, GLOSSARY.md, .scratch/*/spec.md."""
    if path in ("CONTEXT.md", "GLOSSARY.md") or path.startswith("docs/adr/"):
        return True
    parts = path.split("/")
    return len(parts) == 3 and parts[0] == ".scratch" and parts[2] == "spec.md"


def _school_docs_touched(before: dict, cwd: Path) -> bool:
    """matt: изменился ли хоть один документ подхода после снимка до запуска: коммит исполнителя
    (diff HEAD до → HEAD после) или правка рабочего дерева с другим содержимым; файл, грязный
    до запуска с тем же хэшем, изменением исполнителя не считается (review 6b368d8). Отказ git
    молчит (True): предупреждение не ставится наугад."""
    head = _git_read(cwd, "rev-parse", "HEAD")
    committed: str | None = ""
    if head is not None and head.strip() != before["head"]:
        committed = _git_read(cwd, "diff", "--name-only", "--no-renames", "-z",
                              before["head"], head.strip())
    after = _dirty_hashes(cwd)
    if head is None or after is None or committed is None:
        return True
    changed = {path for path in committed.split("\0") if path}
    dirty_before = before.get("dirty") or {}
    absent = object()
    changed.update(path for path in dirty_before.keys() | after.keys()
                   if dirty_before.get(path, absent) != after.get(path, absent))
    return any(_is_school_doc_path(path) for path in changed)


def _blocker_evidence(answer: str) -> bool:
    """Честный блокер: строка, начинающаяся с «Блокер:/Blocker:» (вне код-блоков и цитат),
    и рядом с ней блок фактического вывода (```). Путь «x.py:12» или одиночный бэтик
    выводом не считаются; пример в кавычках внутри другой строки блокером не является
    (review Codex #3)."""
    fence = None
    marker_at = None
    content = False
    offset = 0
    for line in answer.splitlines(keepends=True):
        stripped = line.lstrip()
        match = re.match(r"(`{3,}|~{3,})", stripped)
        if fence:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) and not stripped[len(match.group(1)):].strip():
                if marker_at is not None and content and offset - marker_at <= BLOCKER_WINDOW_CHARS:
                    return True
                fence = None
            elif line.strip():
                content = True
        elif not stripped.startswith(">"):
            if match:
                fence, content = match.group(1), False
            elif BLOCKER_LINE_RE.match(line):
                marker_at = offset
        offset += len(line)
    return False


def _premature_or_blocked(verdict: dict, before: dict, cwd: Path, elapsed_s: float) -> str | None:
    """premature_finish | blocked | self_reported_partial | None. Вызывается только для
    implementation с успешным снимком до запуска. Отказ git после запуска выключает
    детектор (None), не ломая задание. Блокер проверяется только там, где иначе был бы
    premature_finish: правка или коммит — работа, и никакой «Блокер:» в ответе её не
    отменяет (review Codex #3). Частичная работа — HEAD или дерево изменились, а начало
    ответа содержит маркер самоотказа или частичности и честного блокера нет —
    self_reported_partial: статус partial без автоповтора (раньше такая работа получала
    ok: job-20261108T102730-99555f, коммит на 38 строк и ответ «Задание выполнено частично …
    ОТКАЗ»)."""
    head = _git_read(cwd, "rev-parse", "HEAD")
    if head is None:
        return None  # отказ git выключает детектор
    dirty = _dirty_hashes(cwd)
    if dirty is None:
        return None
    answer = verdict.get("answer") or ""
    if head.strip() == before["head"] and dirty == before["dirty"]:
        # код не менялся: пустой финал или честный блокер; порог времени и блокер относятся
        # только сюда (работа была — они частичность не отменяют)
        if elapsed_s >= premature_max_s():
            return None  # работал долго: отказ — решение координатора, не пустой финал
        if _blocker_evidence(answer):
            return "blocked"  # допустимый финал: координатор видит не-ok без повтора
        if PREMATURE_REFUSAL_RE.search(answer[:PREMATURE_ANSWER_HEAD]):
            return "premature_finish"
        return None
    # работа была: самоотчёт о частичности или отказе в итоге ответа — partial без повтора,
    # независимо от времени и от блокера
    summary = _summary_head(answer)
    if PREMATURE_REFUSAL_RE.search(summary) or PARTIAL_SELF_REPORT_RE.search(summary):
        return "self_reported_partial"
    return None


# Открывающая кавычка -> закрывающие символы; содержимое пары не содержит закрывающего и конца строки.
_QUOTE_PAIRS = {"`": "`", "„": "“”", "«": "»", "“": "”", '"': '"'}
# Окно разбора: итог ответа ищется только в начале, длинный хвост не разбирается (линейная защита).
PREMATURE_SCAN_CHARS = 8192


def _strip_quotes(line: str) -> str:
    """Пары кавычек и обратных апострофов заменяются пробелом; незакрытая кавычка остаётся
    как есть. Один проход: позиция ближайшего закрывающего символа кэшируется, поэтому
    разбор линеен даже на строке из одних открывающих кавычек."""
    nxt: dict[str, int] = {}

    def find(closer: str, start: int) -> int:
        cached = nxt.get(closer)
        if cached is not None and (cached == -1 or cached >= start):
            return cached
        found = line.find(closer, start)
        nxt[closer] = found
        return found

    out: list[str] = []
    i, n = 0, len(line)
    while i < n:
        closers = _QUOTE_PAIRS.get(line[i])
        if closers:
            ends = [e for e in (find(c, i + 1) for c in closers) if e != -1]
            if ends:
                out.append(" ")
                i = min(ends) + 1
                continue
        out.append(line[i])
        i += 1
    return "".join(out)


_FENCE_RE = re.compile(r"(`{3,}|~{3,})")
_SUMMARY_HEADING_RE = re.compile(r"\s*#{1,6}\s*Итог", re.I)


def _strip_code_and_quotes(answer: str) -> list[str]:
    """Строки ответа без ограждённых блоков (``` и ~~~, с языком), без строк-цитат (`>`)
    и без содержимого парных кавычек и обратных апострофов."""
    kept: list[str] = []
    fence = None
    for line in answer.splitlines():
        stripped = line.lstrip()
        match = _FENCE_RE.match(stripped)
        if fence:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) and not stripped[len(match.group(1)):].strip():
                fence = None
        elif match:
            fence = match.group(1)
        elif not stripped.startswith(">"):
            kept.append(_strip_quotes(line))
    return kept


def _summary_head(answer: str) -> str:
    """Окно поиска маркера частичности: первый абзац ответа и, если есть заголовок `## Итог`,
    весь первый абзац после него (до пустой строки или следующего заголовка). Код, цитаты и
    кавычки вырезаны: «Добавлен тест на маркер „ОТКАЗ: …“» — не отказ."""
    lines = _strip_code_and_quotes(answer[:PREMATURE_SCAN_CHARS])
    windows: list[str] = []
    paragraph: list[str] = []
    for line in lines:
        if not line.strip():
            if paragraph:
                break
            continue
        paragraph.append(line)
    windows.append("\n".join(paragraph)[:PREMATURE_ANSWER_HEAD])
    for index, line in enumerate(lines):
        if _SUMMARY_HEADING_RE.match(line):
            block: list[str] = []
            for after in lines[index + 1:]:
                if not after.strip():
                    if block:
                        break
                    continue
                if re.match(r"\s*#{1,6}\s", after):
                    break
                block.append(after)
            windows.append("\n".join(block)[:PREMATURE_ANSWER_HEAD])
            break
    return "\n".join(windows)


def _retry_prompt(original: str, answer: str, cwd: Path) -> str:
    """Промпт повтора: исходное задание + блок «Повтор после пустого завершения»
    (диф и начало прошлого ответа проходят redact_secrets)."""
    stat_text = redact_secrets(_git_read(cwd, "diff", "HEAD", "--stat") or "")[-1024:]
    body = redact_secrets(_git_read(cwd, "diff", "HEAD") or "")
    body = body[-(PREMATURE_RETRY_DIFF_CHARS - len(stat_text)):] if body else ""
    diff_section = (stat_text + "\n" + body).strip() if (stat_text or body).strip() else "(правок в рабочей папке нет)"
    answer_head = redact_secrets(answer)[:PREMATURE_RETRY_ANSWER_CHARS]
    return "\n".join(
        [
            original,
            "",
            "## Повтор после пустого завершения",
            "",
            "Прошлый ход закончился отказом без изменения кода (premature_finish). Задание то же.",
            "",
            "Изменения в рабочей папке (git diff, очищено от секретов, хвост ≤ 4 КБ):",
            "```text",
            diff_section,
            "```",
            "",
            "Начало прошлого ответа:",
            "```text",
            answer_head,
            "```",
            "",
            "Требования к этому повтору:",
            "- доведи правку до зелёного теста и закоммить;",
            "- не заканчивай ход, пока код не изменён и тест не зелёный;",
            "- если продолжение невозможно, начни строку с «Блокер: <файл:строка | команда>» и приведи рядом блок фактического вывода (```).",
        ]
    ) + "\n"


def _accepted_work_kind(value) -> str | None:
    """Вид работы в квитанциях и событиях — только из известного списка (суррогаты и прочий мусор отсекаются)."""
    return value if isinstance(value, str) and value in hw_scores.WORK_KINDS else None


def _accepted_school(value) -> str | None:
    """Школа в квитанциях — любая непустая строка: чужое имя не переписывается, а отсутствие —
    не значение (пустую строку восстанавливает источник ниже, совсем без источника — ub)."""
    return value if isinstance(value, str) and value else None


def _receipt_with_request_kind(job: Path, result: dict) -> dict:
    """Итоговая квитанция и событие: недостающие вид работы и школа берутся из request.json
    задания. Одно место для всех путей завершения (успех, отказ, лимит, отмена, сбой запуска,
    восстановление после гибели раннера): ни один итог не теряет заявленный --kind и школу.
    До записи request.json (окно «starting») поля читаются из status.json; не-объект,
    битый JSON и любая ошибка чтения request.json трактуются как пустой запрос. Школа без
    источника — ub: тогда текст ub-mode шёл в каждый запуск."""
    kind = _accepted_work_kind(result.get("work_kind"))
    school = _accepted_school(result.get("school") or result.get("preset"))
    kit = result.get("kit") if isinstance(result.get("kit"), str) and result.get("kit") else None
    for source in ("request.json", "status.json"):
        if kind is not None and school is not None and kit is not None:
            break
        try:
            request = read_json(job / source)
            if not isinstance(request, dict):
                continue
            if kind is None:
                kind = _accepted_work_kind(request.get("work_kind"))
            if school is None:
                school = _accepted_school(request.get("school") or request.get("preset"))
            if kit is None:
                kit = request.get("kit") if isinstance(request.get("kit"), str) and request.get("kit") else None
        except Exception:
            pass
    receipt = {key: value for key, value in result.items() if key != "work_kind"}
    if kind:
        receipt["work_kind"] = kind
    receipt = {**receipt, **_school_fields({"school": school})}
    if kit:
        receipt["kit"] = kit  # недостающий комплект доезжает из request.json, как вид работы и школа
    return receipt


def _receipt_attempts(job: Path) -> list[dict]:
    """Запись фактических запусков (launches.json в каталоге задания): по одному элементу
    на стартовавший процесс, пишется после Popen; повтор, не дошедший до запуска, сюда
    не попадает (ревью #797). Имя не начинается с attempt: префикс attempt* занят
    папками попыток (hw_scores._job_authors считает каждую такую запись квитанцией)."""
    with contextlib.suppress(OSError, ValueError, RecursionError):
        record = read_json(job / "launches.json")
        if isinstance(record, list):
            return [{"agent": entry.get("agent"), "model": entry.get("model"),
                     "effort": entry.get("effort"), "reason": entry.get("reason")}
                    for entry in record if isinstance(entry, dict)]
    return []


def _record_launch(job: Path, launch: dict) -> None:
    """Записать фактически стартовавший процесс в launches.json (после Popen, под замком
    задания): по этой записи итог собирает attempts/final квитанции выбора."""
    record = _receipt_attempts(job)
    record.append(launch)
    write_json(job / "launches.json", record)


def _receipt_selection(job: Path, result: dict) -> dict:
    """Квитанция выбора для итога: неизменяемая часть — из request.json (не читается — из
    самого итога, затем из status.json: окно сбоев между записями), attempts и final — из
    записи фактических запусков; ноль запусков — attempts пуст, final нет. Квитанция
    прежнего формата (attempts внутри самой квитанции) проходит как есть."""
    base = None
    for path in (job / "request.json", job / "status.json"):
        with contextlib.suppress(OSError, ValueError, RecursionError):
            source = read_json(path)
            if isinstance(source, dict) and isinstance(source.get("selection"), dict):
                base = source["selection"]
                break
    if base is None and isinstance(result.get("selection"), dict):
        base = result["selection"]
    if base is None:
        return {}
    if "attempts" in base:  # квитанция записана прежним форматом, с попытками внутри
        return {"selection": base}
    attempts = _receipt_attempts(job)
    selection = {**base, "attempts": attempts}
    if attempts:
        selection["final"] = {"agent": attempts[-1]["agent"], "model": attempts[-1]["model"],
                              "effort": attempts[-1]["effort"]}
    return {"selection": selection}


def write_result(job: Path, result: dict) -> dict:
    """Единственная запись итоговой квитанции: вид работы доезжает до result.json из запроса;
    квитанция выбора — тоже, а её attempts/final собираются из записи фактических
    запусков — несостоявшийся повтор в итог не попадает (ревью #797)."""
    result = {"native_usage": None, **_receipt_with_request_kind(job, result)}
    # как и вид работы выше: битый/нечитаемый request.json — не повод ломать итог
    result = {**result, **_receipt_selection(job, result)}
    env_problems = extract_env_problems(result.get("answer"))
    if env_problems:
        result = {**result, "env_problems": env_problems}
    write_json(job / "result.json", result)
    if env_problems:
        _record_env_problems(job, result, env_problems)
    return result


def _write_job_status(job: Path, status: dict, selection: dict | None = None) -> None:
    """Единая запись status.json задания: квитанцию выбора (selection) переносит эта
    функция во все состояния — starting, running, тайм-аут слота, отмену в ожидании,
    восстановление и итог. Явный аргумент сильнее; без него квитанция берётся из прежнего
    статуса, затем из request.json — прямой записи статуса без квитанции нет (ревью #797,
    круг 3: раньше её стирали тайм-аут слота, отмена в ожидании и восстановление)."""
    if not isinstance(selection, dict):
        with contextlib.suppress(OSError, ValueError, RecursionError):
            previous = read_json(job / "status.json")
            if isinstance(previous, dict) and isinstance(previous.get("selection"), dict):
                selection = previous["selection"]
    if not isinstance(selection, dict):
        with contextlib.suppress(OSError, ValueError, RecursionError):
            request = read_json(job / "request.json")
            if isinstance(request, dict) and isinstance(request.get("selection"), dict):
                selection = request["selection"]
    if status.get("state") == "cancelled" and _earlier_stop_unconfirmed(job):
        status = {**status, "survivors_unverified": True}
    write_json(job / "status.json", {**status, **({"selection": selection} if isinstance(selection, dict) else {})})


def append_job_event(job: Path, result: dict) -> bool:
    """Итоговое событие задания: вид работы — тот же, что в квитанции (из request.json)."""
    return hw_events.append_event(_receipt_with_request_kind(job, result))


def _move_attempt(job: Path, n: int, retry_prompt: str) -> None:
    """Первая попытка переезжает в job/attempt-N (stdout, stderr, result, status, command),
    рядом retry_prompt.md; request.json и .lock остаются в корне задания. Файла может уже
    не быть: status.json переезжает при публикации running между попытками (review Codex #2)."""
    attempt = job / f"attempt-{n}"
    attempt.mkdir(mode=0o700, exist_ok=True)
    for name in ("stdout.txt", "stderr.txt", "command.json", "result.json", "status.json"):
        source = job / name
        if source.exists() and not (attempt / name).exists():
            source.replace(attempt / name)  # archived status.json переехал при публикации running
    with private_file(attempt / "retry_prompt.md") as handle:
        handle.write(retry_prompt.encode("utf-8"))


def _earlier_stop_unconfirmed(job: Path) -> bool:
    """Сессия какой-то из прошлых попыток не подтвердила остановку: после отмены она ещё может писать (#527)."""
    for path in job.glob("attempt-*/result.json"):
        with contextlib.suppress(OSError, ValueError, TypeError):
            if "stop_unconfirmed" in read_json(path):
                return True
    return False


def _finish_first_attempt(job: Path, result: dict, attempts: list, *, cancelled: bool) -> dict:
    """Попытка без повтора получает цельную терминальную пару под замком: отмена между
    попытками побеждает (как в финальном переходе _run_task_once, аудит HWR-A05); сбой
    подготовки возвращает отказ попытки 1 с живым status.json (review Codex #2). Готовая
    терминальная пара от неудавшегося повтора не переписывается."""
    if cancelled:
        result = {**result, "status": "failed", "reason": "cancelled"}
    receipt = {
        "state": "cancelled" if result["reason"] == "cancelled" else "failed",
        "reason": result["reason"],
        "rc": result.get("rc"),
        "task_id": result.get("task_id"),
        "owner": result.get("owner"),
        **_school_fields(result),
        "kit": result.get("kit"),  # комплект первой попытки не теряется в статусе отказа повтора
        "kit_reason": result.get("kit_reason"),  # и его причина (ADR 0001)
        **({"retry_refused": result["retry_refused"]} if result.get("retry_refused") else {}),  # причина отказа от повтора видна в квитанции (ревью #1215)
        "timeout_s": result.get("timeout_s"),
        "stall_timeout_s": result.get("stall_timeout_s"),
        "attempts": attempts,
        "agent": result.get("agent"),
        "started_at": result.get("started_at"),
        "finished_at": time.time(),
        "duration_s": result.get("elapsed_s"),
    }
    with job_lock(job):
        cancelled = cancelled or _cancelled(job)
        if cancelled:
            result = {**result, "status": "failed", "reason": "cancelled"}
            receipt.update(state="cancelled", reason="cancelled")
        if "stop_unconfirmed" in result:  # только для статуса: в квитанцию признак не идёт
            result = dict(result)
            if result.pop("stop_unconfirmed") or cancelled:
                receipt["survivors_unverified"] = True
        with contextlib.suppress(OSError):
            status_path = job / "status.json"
            existing_terminal = False
            if not cancelled and (job / "result.json").exists() and status_path.exists():
                with contextlib.suppress(OSError, ValueError):
                    existing_terminal = read_json(status_path).get("state") in ("done", "failed", "cancelled", "lost")
            if existing_terminal:
                return result  # готовая пара от неудавшегося повтора честнее — не трогаем
            if cancelled or not (job / "result.json").exists():
                result = write_result(job, result)
            _write_job_status(job, receipt, result.get("selection"))
    append_job_event(job, result)  # повтор не начался: итог задания всё равно в журнале событий
    return result


def _deferred_receipt(result: dict) -> bool:
    """Причины отложенной квитанции: попытка с defer_premature пару статус+квитанция не пишет —
    её пишет _run_task (автоповтор или итог). Одна проверка для обеих сторон."""
    reason = result.get("reason")
    return (reason == "premature_finish"
            or (reason == "limit" and result.get("limit_retry_safe") and not result.get("substituted_from"))
            or (reason == "rate_limited" and result.get("rate_limit_code") == "1302"))


def _finish_retry(job: Path, result: dict, attempts: list, *, deferred: bool) -> dict:
    """Итог повтора, после которого цикл повторов не продолжается. Отложенная квитанция
    (premature_finish, квота без лестницы) пишется здесь той же записью, что и на исчерпании
    срока или отмене; иначе пару написал сам повтор, и она не трогается (partial не становится
    failed). До правки отложенный итог возвращался без result.json: задание кончилось, а
    status.json остался running (review Codex #679, круг 4)."""
    if deferred and _deferred_receipt(result):
        return _finish_first_attempt(job, result, attempts, cancelled=False)
    return result


def _board_event(job, *, start=None, close=False):
    """Projection failure never changes the native job receipt or admission."""
    try:
        if start is not None:
            hw_board.register('hw-run-job', job.name, **start)
        else:
            request = read_json(job / 'request.json')
            hw_board.pulse(job.name, request.get('owner') or 'hw-run:unattributed', close=close)
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError):
        print('hw-run warning: board unavailable', file=sys.stderr)


def _model_has_levels(agent_id: str, model: str) -> bool:
    """Есть ли у модели уровни — тем же путём, каким явный запуск читает их в _resolve_plan
    (запись агента → family_block → models[key] → efforts). Модель с пустым efforts (уровней
    нет вовсе) явный запуск пускает без уровня; «только max/ultra» — это уровни есть, и без
    явного --effort запуск не состоится (ревью #797, заметка 1)."""
    try:
        block = model_registry().family_block(roster_entry(agent_id).get("hw_run") or {})
    except model_registry().RegistryError as exc:
        raise HwRunError(f"model registry unusable: {exc}") from exc
    entry = (block.get("models") or {}).get(model)
    if not isinstance(entry, dict):
        return True  # модели нет в реестре: про уровни ничего не известно — прежний отказ
    return bool(entry.get("efforts"))


def _resolve_auto_agent(kwargs: dict) -> tuple[str, dict]:
    """`--agent auto` (только правки, --task-mode implementation): связку (агент, модель,
    уровень) выбирает suggest_choice — тот же выбор, что печатает `hw-run suggest` для этого
    типа задачи (лестница scoring.ladder, роль, квоты, оценки, rework_margin). Дальше связка
    проходит все штатные проверки запуска, как явная: роль, доли, квоты, ночь, подмены.
    Допустимых кандидатов нет — отказ с причинами отсечения (задание не стартует); все
    оценки ниже порога — сильнейшая связка с below_threshold в квитанции и предупреждением.
    Модель без уровней (пустой efforts ростера) запускается без уровня, как явный --agent
    с ней; уровни есть, а подсказка не выбрала (только max/ultra) — отказ «нужен явной
    --effort» (_model_has_levels).
    Явный --effort сильнее подсказки: он идёт в план как названный уровень, а подсказка —
    только строкой «кандидат» (candidate) в квитанции; авто-уровень передаётся плану
    предложением (effort_proposed) ТОЛЬКО без явного --effort — иначе effort_choice отдал
    бы предложению победу над явным уровнем, а ступень автоповтора обязана поднимать и
    явный уровень (канон, docs/HW_RUN_SECURITY.md). --model с auto не сочетается.
    Возвращает (агент, kwargs с model/effort_proposed/selection)."""
    write = kwargs.get("write") or kwargs.get("task_mode") == "implementation"
    if not write:
        raise HwRunError("--agent auto выбирает исполнителя правки: добавь --task-mode "
                         "implementation; для ревью — hw-run review-pick (ADR 0002) или hw-review")
    if kwargs.get("model") is not None:
        raise HwRunError("--agent auto не сочетается с --model: связку выбирает авто-подбор")
    kind = kwargs.get("kind")
    if kind is not None and kind not in hw_scores.WORK_KINDS:
        # то же правило и текст, что у ядра: значение не повторяется (может быть секретом)
        raise HwRunError("вид работы должен быть одним из: " + ", ".join(hw_scores.WORK_KINDS))
    task_type = kwargs.get("task_type")
    if kind is not None and task_type is None:
        task_type = hw_scores.task_type_of_kind(kind)
    if kind in ("review", "check") or task_type in ("check", "review"):
        # то же правило, что у ядра (_run_task_once), до подбора: авто — только правки, а
        # ревью-виды уводили бы подбор на роль reviewer до отказа ядра
        raise HwRunError("ревью идёт в режиме review: --kind review|check и --task-type review|check "
                         "не сочетаются с --write и --task-mode implementation")
    task_type = hw_scores.normalize_task_type(task_type, "implementation")
    detail: dict = {}
    named = kwargs.get("effort")  # явный уровень сильнее подсказки: каталог сверяется с ним
    launch_id = None if named is None else _launch_id(
        lambda agent, model: resolve_plan(agent, model, named, effort_reason=kwargs.get("effort_reason"),
                                          task_mode="implementation"))
    try:
        (agent, model, effort), why = hw_scores.suggest_choice(
            task_type, detail=detail, records=kwargs.get("auth_records"), now=kwargs.get("auth_now"),
            launch_id=launch_id)
    except hw_scores.ScoresError as exc:
        raise HwRunError(f"--agent auto: {exc}") from exc
    if effort is None and kwargs.get("effort") is None and _model_has_levels(agent, model):
        raise HwRunError("--agent auto: для выбранной модели нужен явный --effort")
    if detail.get("below_threshold"):
        print(f"hw-run warning: авто-выбор ниже порога качества — сильнейшая связка ({why})",
              file=sys.stderr)
    print(f"выбор: auto → {agent}/{model}/{effort or '-'} ({why})", file=sys.stderr)
    selection = {
        "source": "auto",
        "candidate": {"agent": agent, "model": model, "effort": effort},
        "why": why,
        "below_threshold": bool(detail.get("below_threshold")),
    }
    kwargs = {**kwargs, "model": model, "selection": selection}
    if kwargs.get("effort") is None and effort is not None:
        kwargs = {**kwargs, "effort_proposed": effort}
    return agent, kwargs


def _completed_selection(selection: dict | None, task_type: str, plan: dict, effort) -> dict:
    """Неизменяемая часть квитанции выбора (`selection` в request.json): auto — кандидат
    suggest_choice и связка первого запуска, явный --agent — тот же формат без кандидата.
    launched — связка первой попытки; повтор получает готовую квитанцию попытки 1 и не
    пересчитывает источник и расхождение. attempts и final в итог дописывает write_result
    из записи фактических запусков (ревью #797, круг 3: квитанция в request.json
    стабильнее повтора, несостоявшегося повтора в ней нет)."""
    current = {"agent": plan["agent"], "model": plan["model_key"], "effort": effort}
    receipt = (selection if isinstance(selection, dict)
               and isinstance(selection.get("launched"), dict) else None)
    if receipt is not None:  # повтор: квитанцию попытки 1 передал _run_task, она неизменна
        return {**receipt, "task_type": task_type}
    if selection is None:
        selection = {"source": "explicit", "candidate": None}
    source, candidate, why = (selection.get("source", "explicit"),
                              selection.get("candidate"), selection.get("why"))
    below, diverged = bool(selection.get("below_threshold")), None
    launched = current
    cand = candidate or {}
    if cand and launched != cand:
        if plan.get("substitution_reason"):
            diverged = plan["substitution_reason"]
        elif plan.get("human_effort") is not None and cand.get("effort") != launched["effort"]:
            diverged = f"явный --effort {plan['human_effort']}"
        else:
            diverged = "план запуска пересчитал уровень или связку"
    elif not cand and plan.get("substitution_reason"):
        diverged = plan["substitution_reason"]
    return {"source": source, "task_type": task_type, "candidate": candidate,
            "launched": launched, "why": why, "below_threshold": below,
            "diverged_because": diverged}


def plan_task(agent_id: str, prompt: str, **kwargs) -> dict:
    """План запуска (`task --plan-only`): путь запуска до плана и стоп — без квоты запуска,
    песочницы, повтора, доски и папки задания. `--agent auto` показывает предварительный
    выбор (selection в журнале) тем же авто-подбором, ничего не запуская. Возвращает план
    plan_launch."""
    if agent_id == AUTO_AGENT_ID:
        records, now = _auth_records_now(kwargs.get("auth_records"), kwargs.get("auth_now"))
        kwargs = {**kwargs, "auth_records": records, "auth_now": now}
        agent_id, kwargs = _resolve_auto_agent(kwargs)
    return _run_task_once(agent_id, prompt, plan_only=True, **kwargs)


def run_task(agent_id: str, prompt: str, **kwargs) -> dict:
    result = _run_task(agent_id, prompt, **kwargs)
    if result.get('job_dir'):
        _board_event(Path(result['job_dir']), close=True)
    return result


def _rate_limit_sleep(seconds: float) -> None:
    time.sleep(seconds)


def _provider_slot_sleep(seconds: float) -> None:
    time.sleep(seconds)


def _provider_slot_log(line: str) -> None:
    print(line, file=sys.stderr)


def _senior_1302(result: dict | str) -> bool:
    return provider_slots.is_senior_1302(result)


def _large_downgrade_1302(result: dict) -> bool:
    return provider_slots.is_large_downgrade_1302(result)


def _rate_limit_1302_replacement_plan(result: dict, *, records: list[dict] | None = None,
                                      now: float | None = None, **kwargs) -> dict:
    records, now = _auth_records_now(records, now)
    plan = provider_slots.rate_limit_1302_replacement_plan(
        result,
        roster_entry=roster_entry,
        resolve_plan=resolve_plan,
        error_cls=HwRunError,
        **kwargs,
    )
    if hw_scores.auth_excluded(plan["agent"], records, now):
        raise HwRunError("rate_limit 1302: сбой входа (auth) у замены")
    if hw_scores.catalog_gone(plan["cli"], plan.get("provider"), (plan["resolved_model_id"],), now):
        raise HwRunError(f"rate_limit 1302: у замены {hw_scores.CATALOG_GONE}")
    if _monthly_quota_block_reason(plan) is not None:  # тот же месячный блок, что у обычного плана (#733)
        raise HwRunError("rate_limit 1302: у замены исчерпана месячная квота")
    return plan


def _run_task(agent_id: str, prompt: str, **kwargs) -> dict:
    """Одно задание hw-run: обычный запуск, а при premature_finish — ровно один автоповтор
    с дополненным промптом в ту же рабочую папку (квитанция одна, attempts в итоге).
    Между попытками status.json живёт и показывает running (с attempts): cancel в окне
    подготовки и переноса действительно отменяет, параллельный status не видит пропажи
    файла (review Codex #2)."""
    # Один сырой снимок на задание, включая подбор, квотную замену и автоповторы.
    # Переданные сверху журнал/время (тесты) используются как есть; без передачи журнал
    # и часы перед решением о повторе читаются заново: сбой входа между попытками виден.
    injected_auth = kwargs.get("auth_records") is not None or kwargs.get("auth_now") is not None
    records, now = _auth_records_now(kwargs.get("auth_records"), kwargs.get("auth_now"))
    kwargs = {**kwargs, "auth_records": records, "auth_now": now}
    # --agent auto (правки): связка выбирается здесь один раз — попытка 1, автоповтор и
    # лестница получают конкретного агента, а не второй запуск подбора на повторе.
    if agent_id == AUTO_AGENT_ID:
        agent_id, kwargs = _resolve_auto_agent(kwargs)
    # Рабочая папка резолвится один раз на входе задания (#755, остаток #741): попытка 1,
    # автоповтор и лестница получают уже резолвнутый путь — алиас-симлинк, переправленный
    # между попытками, не уводит повтор в другую папку при старом request.json. Несуществующая
    # папка здесь не отказ: попытка 1 даст свой обычный отказ (квитанция launch_failed).
    if kwargs.get("workdir") is not None:
        try:
            kwargs = {**kwargs, "workdir": Path(kwargs["workdir"]).resolve(strict=True)}
        except OSError:
            pass
    # Автор ревю и его модель нормализуются один раз на входе и дальше хранятся и передаются
    # нормализованными: автор с пробелами по краям принят на старте — и на автоповторе это тот же
    # автор, а не «не найден в roster».
    for key in ("reviews_author", "reviews_author_model"):
        if isinstance(kwargs.get(key), str):
            kwargs = {**kwargs, key: kwargs[key].strip()}
    # Снимок проверки один на задание и только в памяти: повтор идёт в ту же папку,
    # где уже поработал первый исполнитель, — эталон оттуда брать нельзя.
    check_state: dict = {}
    exact_route = any(kwargs.get(key) is not None for key in ("review_author_families", "advisor_source_vendor"))
    _HERMES_REFUSED.set(None)
    for tries_left in reversed(range(HERMES_REFUSED_TRIES)):
        try:
            result = _run_task_once(agent_id, prompt, defer_premature=not exact_route, check_state=check_state, **kwargs)
            break
        except HermesRefused as exc:
            # Имя назвал вызывающий — отказ. Hermes был заменой — план строится заново, уже без него:
            # предфильтр видит не всякую причину (деньги под замком, поток надзора).
            _HERMES_REFUSED.set(str(exc))
            if not tries_left or (roster_entry(agent_id).get("hw_run") or {}).get("cli") == "hermes":
                raise
    if exact_route:
        return result
    monthly_retry = (result.get("reason") == "limit" and result.get("limit_retry_safe")
                     and not result.get("substituted_from"))
    rate_retry = (result.get("reason") == "rate_limited" and result.get("rate_limit_code") == "1302")
    # Первый повтор после 1302 на старшей модели (шаг вниз, _senior_1302) идёт сразу и без
    # паузы. 1302 младшей модели получает те же нарастающие паузы 30/60/120 с, что и 1302 без
    # шага вниз, и нового шага вниз не делает: все повторы после шага вниз идут той же связкой.
    rate_substitute = rate_retry and _senior_1302(result)
    if (result.get("status") != "failed"
            or (result.get("reason") != "premature_finish" and not monthly_retry and not rate_retry)):
        return result
    job = Path(result["job_dir"])
    replacement = None
    effort_escalated = False
    # Журнал и время для отсечения сбоя входа у автоматических повторов: переданные сверху —
    # как дали (тесты); иначе свежее чтение одно на повтор перед решением (_auth_records_now),
    # не снимок старта задания, и на каждого кандидата не перечитывается.
    retry_records, retry_now = (records, now) if injected_auth else _auth_records_now(None, None)
    # Попытка 2 получает те же свежие значения в своих kwargs: её собственный план (_task_plan/
    # _live_plan, замена 1302) видит сбой входа, дописанный между попытками. При переданных
    # сверху журнале/времени (тесты) присвоение ничего не меняет: значения остаются как дали.
    kwargs = {**kwargs, "auth_records": retry_records, "auth_now": retry_now}
    # О ревью заявлено (флаг автора, риска или модели автора): замена при лимите проходит ту же проверку.
    if result.get("mode") == "review" and kwargs.get("reviewed_job_id") is not None:
        # --reviews JOB: то же объявление, что у первой попытки, — автор, риск и все модели автора из
        # квитанции цели (квитанция первой попытки хранит его же: request.json).
        review = _review_of_target(
            kwargs["reviewed_job_id"], kwargs.get("reviews_author"), list(kwargs.get("review_risk") or []),
            kwargs.get("reviews_author_model"))
        kwargs = {**kwargs, "reviews_author": review[0], "review_risk": review[1], "reviews_author_model": review[2]}
    else:
        review = ((kwargs["reviews_author"], list(kwargs.get("review_risk") or []), kwargs.get("reviews_author_model"))
                  if result.get("mode") == "review" and kwargs.get("reviews_author") else None)
    if monthly_retry:
        try:
            # восстанавливается именно тот план, которым шла попытка 1 (как у замены 1302):
            # без признака рискованного ревью план поднял бы версию — лимит искался бы под чужим ключом
            original = resolve_plan(agent_id, kwargs.get("model"), kwargs.get("effort"),
                                    fast_ok=kwargs.get("fast_ok", False), task_mode=result.get("mode"),
                                    effort_reason=kwargs.get("effort_reason"),
                                    proposed=kwargs.get("effort_proposed"),
                                    confirmed_only=_risk_review(review), work_kind=result.get("work_kind"))
            reason = hw_limits.reason(original["quota_key"], hw_limits.active())
            if reason is None:
                return _finish_first_attempt(job, result, [], cancelled=False)
            # review передаётся только объявленным: прежняя форма вызова — и у подменённых тестами заглушек
            replacement = (_fallback_plan(original, result["task_type"], result["mode"], reason,
                                          review=review, records=retry_records, now=retry_now)
                           if review else _fallback_plan(original, result["task_type"], result["mode"], reason,
                                                         records=retry_records, now=retry_now))
        except (HwRunError, hw_scores.ScoresError, OSError, ValueError):
            return _finish_first_attempt(job, result, [], cancelled=False)
    elif rate_substitute:
        try:
            # замена 1302 — тот же признак рискованного ревью: итоговый ключ проверяется
            # планом (PR-4a, инвариант 3), не только входом умолчания
            replacement = _rate_limit_1302_replacement_plan(
                result, confirmed_only=_risk_review(review), records=retry_records, now=retry_now, **kwargs)
        except (HwRunError, hw_scores.ScoresError, OSError, ValueError) as exc:
            # причина отказа от замены остаётся в итоге задания (ревью #1215), не только в логе
            return _finish_first_attempt(job, {**result, "retry_refused": str(exc)}, [], cancelled=False)
        if review is not None:
            try:
                # Объявленное ревью: замена проходит ту же проверку ревьюера до запуска
                # повтора. У ступени вниз (младшая модель) допуска ADR 0002 без риска нет —
                # иначе отказ приходил уже из повтора, после подготовки попытки.
                _check_review_plan(replacement["agent"], review, replacement)
            except hw_scores.ScoresError as exc:
                # Допустимой ступени вниз для объявленного ревью нет: повтор не начинается,
                # итог — квитанция попытки 1 с пояснением (значения автора не повторяются).
                refused = {**result, "substitution_refused":
                           f"шаг вниз после 1302 не допущен при объявленном ревью: {exc}"}
                return _finish_first_attempt(job, refused, [], cancelled=False)
    elif not rate_retry:
        # Автоповтор после пустого завершения идёт на ступень выше: следующий уровень в
        # efforts той же модели, без ступени — следующая связка лестницы типа (механизм
        # suggest), нет и её — повтор той же связкой как раньше. Повтор ровно один
        # (PREMATURE_RETRY_LIMIT); месячный повтор по лимиту этот путь не трогает.
        step = _premature_step_up(result)
        if step is not None:
            # Исходный --effort не подменяется: ступень — proposed, источник посчитает план.
            kwargs = {**kwargs, "effort_proposed": step}
            effort_escalated = True
        else:
            replacement = _premature_ladder_plan(result, result["task_type"], result["mode"], review=review,
                                                 records=retry_records, now=retry_now)
    retry_reason = result["reason"]
    timeout_s = kwargs.get("timeout_s")
    attempts = [{
        "n": 1,
        "reason": retry_reason,
        "elapsed_s": result.get("elapsed_s"),
        "answer_head": (result.get("answer") or "")[:200],
        "agent": result.get("agent"),
        "started_at": result.get("started_at"),
        "model_key": result.get("model_key"),
        "effort": result.get("effort"),
    }]
    cancelled = False
    try:
        with job_lock(job):
            if _cancelled(job):
                cancelled = True
            else:
                # Терминальная квитанция попытки 1 переезжает в attempt-1 сразу; pid —
                # попытки 1 (cancel в этом окне делает холостой kill_group), runner —
                # живой процесс run_task: только он делает job_status/cancel честными.
                attempt = job / "attempt-1"
                attempt.mkdir(mode=0o700, exist_ok=True)
                previous = job / "status.json"
                keep: dict = {}
                if previous.exists():
                    keep = {k: v for k, v in read_json(previous).items()
                            if k in ("pid", "pid_start")}
                _write_job_status(attempt, {"state": "failed", "reason": retry_reason}, result.get("selection"))
                write_json(attempt / "result.json", result)
                running = {"state": "running", "reason": None, **keep,
                           "runner_pid": os.getpid(), "runner_start": start_ticks(os.getpid()),
                           "task_id": result.get("task_id"), "owner": result.get("owner"),
                           **_school_fields(result),  # школа первой попытки
                           "work_kind": _accepted_work_kind(result.get("work_kind")),  # вид первой попытки: гибель раннера в окне повтора не теряет его (ревью #662)
                           "attempts": attempts, "agent": result.get("agent"), "started_at": result.get("started_at")}
                _write_job_status(job, running, result.get("selection"))
        if cancelled:
            return _finish_first_attempt(job, result, attempts, cancelled=True)
        # Подготовка (два git-чтения до 10 с каждая) съедает бюджет повтора: остаток
        # считается после неё (review Codex #4).
        prep_started = time.monotonic()
        queued = 0.0  # ожидание слота повторами: в срок задания не входит, как и у первой попытки

        def _remaining() -> float | None:
            """Остаток --timeout: первая попытка, подготовка, паузы и повторы — без очередей."""
            return None if timeout_s is None else float(timeout_s) - (
                float(result.get("elapsed_s") or 0.0) + (time.monotonic() - prep_started) - queued)

        if rate_retry and not rate_substitute:
            if timeout_s is not None and float(timeout_s) - float(result.get("elapsed_s") or 0.0) <= 30:
                return _finish_first_attempt(job, result, attempts, cancelled=False)
            _rate_limit_sleep(30)
        retry_prompt = (prompt if (monthly_retry or rate_substitute or rate_retry)
                        else _retry_prompt(prompt, result.get("answer") or "", Path(result["workdir"])))
        if len(retry_prompt.encode("utf-8")) > MAX_FINAL_PROMPT_BYTES - SCHOOL_SKILL_LIMIT - 1024:
            return _finish_first_attempt(job, result, attempts, cancelled=False)
        remaining = _remaining()
        if remaining is not None and remaining <= 0:
            return _finish_first_attempt(job, result, attempts, cancelled=False)  # повтора нет
        with job_lock(job):
            if _cancelled(job):
                cancelled = True  # повтор не стартует: отмена победила между попытками
            else:
                _move_attempt(job, 1, retry_prompt)
                # Перенос убрал status.json: running возвращается под тем же замком.
                _write_job_status(job, running, result.get("selection"))
        if cancelled:
            return _finish_first_attempt(job, result, attempts, cancelled=True)
        # Паузы 1302 одной и той же модели — 30, 60, 120 с, каждый следующий повтор после своей.
        # Без шага вниз первые 30 с взяты до цикла: в цикле 60 и 120, всего три повтора. После
        # шага вниз первый повтор — сам шаг вниз, без паузы: в цикле все три, ещё три повтора на
        # младшей модели, без нового шага вниз. Прочий автоповтор (пустое завершение, квота) — один.
        waits = (30, 60, 120) if rate_substitute else (60, 120) if rate_retry else ()
        retries = 1 + len(waits)
        used_continues = result.get("auto_continues") or 0  # лимит автопродолжений — на всё задание
        for retry_number in range(1, retries + 1):
            # Отложенную квитанцию повтора пишет следующий шаг цикла: новый 1302 — в attempt-N,
            # любой иной итог — итоговой парой (_finish_retry).
            deferred = retry_number < retries
            for tries_left in reversed(range(HERMES_REFUSED_TRIES)):
                try:
                    current = _run_task_once(agent_id, retry_prompt, job=job, prior_attempts=attempts,
                                             replacement_plan=replacement, prior_switches=result.get("model_switches"),
                                             prior_continues=used_continues,
                                             effort_escalated=effort_escalated, check_state=check_state,
                                             defer_premature=deferred,
                                             **{**kwargs, "timeout_s": remaining, "task_id": result.get("task_id"),
                                                "owner": result.get("owner"), "selection": result.get("selection")})
                    break
                except HermesRefused as exc:
                    if not tries_left or not monthly_retry:
                        raise
                    _HERMES_REFUSED.set(str(exc))
                    replacement = _fallback_plan(original, result["task_type"], result["mode"], reason,
                                                 review=review, records=retry_records, now=retry_now)
                    with job_lock(job):  # процесс не стартовал: пустые файлы вывода мешают следующему
                        for name in ("stdout.txt", "stderr.txt"):
                            (job / name).unlink(missing_ok=True)
            queued += current.get("slot_waited_s") or 0.0
            if not (deferred and current.get("reason") == "rate_limited"
                    and current.get("rate_limit_code") == "1302"):
                return _finish_retry(job, current, attempts, deferred=deferred)
            used_continues = current.get("auto_continues") or used_continues
            attempts.append({"n": retry_number + 1, "reason": current["reason"],
                             "elapsed_s": current.get("elapsed_s"), "answer_head": (current.get("answer") or "")[:200],
                             "agent": current.get("agent"), "started_at": current.get("started_at"),
                             "model_key": current.get("model_key"),
                             "effort": current.get("effort")})
            with job_lock(job):
                if _cancelled(job):
                    cancelled = True
                else:
                    attempt = job / f"attempt-{retry_number + 1}"
                    attempt.mkdir(mode=0o700, exist_ok=True)
                    write_json(attempt / "result.json", current)
                    _write_job_status(attempt, {"state": "failed", "reason": current["reason"]}, current.get("selection"))
                    _move_attempt(job, retry_number + 1, retry_prompt)
                    running.update(attempts=attempts, agent=current.get("agent"), started_at=current.get("started_at"))
                    _write_job_status(job, running, current.get("selection"))
            if cancelled:
                return _finish_first_attempt(job, current, attempts, cancelled=True)
            delay = waits[retry_number - 1]
            remaining = _remaining()
            if remaining is not None and remaining <= delay:
                return _finish_first_attempt(job, current, attempts, cancelled=False)
            _rate_limit_sleep(delay)
            remaining = _remaining()
            if remaining is not None and remaining <= 0:
                return _finish_first_attempt(job, current, attempts, cancelled=False)
            retry_prompt = prompt if rate_retry else _retry_prompt(prompt, current.get("answer") or "", Path(current["workdir"]))
        return current
    except CleanerUnavailable as exc:
        result = {**result, "status": "failed", "reason": "cleaner_unavailable", "error": str(exc)}
        return _finish_first_attempt(job, result, attempts, cancelled=False)
    except (hw_scores.ScoresError, ClaudeWorkerRefused) as exc:
        # Повтор не начался: проверка роли ревьюера или доли отклонила план (подмена правила не
        # обходит). Квитанция попытки 1 возвращается целиком — result.json и терминальный
        # status.json, задание не висит в running; причина отказа — в заметках итога.
        result = {**result, "notes": sorted({*result.get("notes", []), f"повтор не начался: {exc}"})}
        return _finish_first_attempt(job, result, attempts, cancelled=False)
    except (HwRunError, OSError, ValueError) as exc:
        # Повтор не начался: квитанция первой попытки возвращается целиком —
        # result.json и терминальный status.json.
        if isinstance(exc, HwRunError):
            result = {**result, "retry_refused": str(exc)}
        return _finish_first_attempt(job, result, attempts, cancelled=False)


# --- job store --------------------------------------------------------------------------------


def jobs_root() -> Path:
    return Path(os.environ.get("HW_RUN_JOBS", DEFAULT_JOBS))


def workspace_dir() -> Path:
    """One stable, empty cwd for every job. The CLIs put the working directory into the system
    prompt; a new directory per job changed the prompt prefix and killed the provider's prompt
    cache (opencode 25.10: ~10 -> 48k uncached input tokens, 6 -> 10 s). Jobs run with an explicit
    --workdir when they need files; each job's own files stay in its job folder."""
    path = jobs_root() / "_workspace"
    private_directory(jobs_root())
    private_directory(path)
    return path


def default_workdir() -> Path:
    """No --workdir: run where the caller stands, so hw-run works in any repo (owner 28.10; the
    empty _workspace made agents report "project not indexed"). The cwd is stable per repo, so the
    prompt prefix still caches across repeated jobs. Only a vanished cwd falls back to _workspace.
    Implementation mode still refuses to run without an explicit --workdir."""
    try:
        return Path.cwd()
    except OSError:
        return workspace_dir()


def _inside_git_repo(cwd: Path) -> bool:
    """cwd сам или любой его родитель — git-репозиторий: .git есть (каталог, файл субмодуля
    или worktree). Дорога вверх — по resolve(): симлинк на подпапку репозитория не прячет
    его .git, а «..» в относительном пути не добавляет фальшивых родителей. Ошибка
    resolve — «не в репо»: дальше решает обычная проверка refuse_broad_workdir
    (возврат Codex по a6756f3, P2)."""
    try:
        start = cwd.resolve(strict=False)
    except OSError:
        return False
    return any(os.path.lexists(folder / ".git") for folder in (start, *start.parents))


def refuse_broad_workdir(cwd: Path) -> None:
    """Слишком широкая рабочая папка — отказ сразу, до замка задач и до любых обходов:
    старт с десятками вложенных репозиториев держал бы общую очередь минутами (дефект
    11.11). Считаются только git-репозитории первого уровня — проверка дешёвая, внутрь
    не заходим; нечитаемая папка здесь не отказ — она упадёт дальше со своей ошибкой.
    Внутри самого git-репозитория (cwd или любой родитель содержит .git) лимит не
    действует: репозиторий с субмодулями и подпапка репозитория — законное рабочее
    место, а не «общий каталог всех проектов» (возврат Codex по b1d9ea0, P2)."""
    if _inside_git_repo(cwd):
        return
    try:
        entries = list(os.scandir(cwd))
    except OSError:
        return
    # lexists, а не Path.exists: .git внутри нечитаемого соседа даёт EACCES, а не краш —
    # такой сосед просто не считается репозиторием (каталог и файл субмодуля одинаковы).
    repos = [entry.name for entry in entries
             if entry.is_dir(follow_symlinks=False) and os.path.lexists(cwd / entry.name / ".git")]
    if len(repos) > WORKDIR_MAX_NESTED_REPOS:
        raise HwRunError(
            f"workdir содержит {len(repos)} вложенных git-репозиториев первого уровня "
            f"(лимит {WORKDIR_MAX_NESTED_REPOS}); укажите worktree задачи или один репозиторий"
        )


def private_directory(path: Path) -> None:
    """Create only missing owned state directories; refuse unsafe existing targets."""
    missing = []
    cursor = path
    while not cursor.exists() and not cursor.is_symlink():
        missing.append(cursor)
        cursor = cursor.parent
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass  # другой поток/процесс создал первым; безопасность проверит lstat ниже
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise PermissionError(errno.EACCES, "job directory is not private and owned")


def private_file(path: Path, *, exclusive: bool = True, buffering: int = -1):
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    if exclusive:
        flags |= os.O_EXCL
    return os.fdopen(os.open(path, flags, 0o600), "wb" if exclusive else "a+b", buffering=buffering)


def write_json(path: Path, data: dict) -> None:
    if path.name in ("status.json", "result.json") and "owner" in data:
        data = {**data, "owner": _effective_job_owner(path.parent, data["owner"])}
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    handle = private_file(tmp)
    try:
        with handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))
        tmp.replace(path)
    except (Exception, KeyboardInterrupt):
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


@contextlib.contextmanager
def _open_directory_without_links(path: Path):
    """Pin each parent directory in turn instead of resolving review-writable path names."""
    parts = path.absolute().parts
    if ".." in parts:
        raise OSError(errno.EINVAL, "unsafe directory path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with contextlib.ExitStack() as opened:
        fd = None
        for name in parts:
            fd = os.open(name, flags, dir_fd=fd)
            opened.callback(os.close, fd)
        yield fd


def read_job_text(path: Path, errors: str = "strict") -> str:
    """A job file without following links: neither the job dir nor the file may be a
    symlink, and only a regular file is read (review 30.10: a swapped link leaked outside
    data into status/result)."""
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        return handle.read().decode("utf-8", errors=errors)


def read_json(path: Path) -> dict:
    return json.loads(read_job_text(path))


def _flock_until(fd: int, deadline: float, check_interrupt=None) -> bool:
    while True:
        if check_interrupt is not None:
            check_interrupt()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.05, remaining))


@contextlib.contextmanager
def job_lock(job: Path, *, deadline: float | None = None, check_interrupt=None):
    """Serialise job state transitions between the runner, status, cancel and handoff."""
    with private_file(job / ".lock", exclusive=False) as handle:
        if deadline is None:
            fcntl.flock(handle, fcntl.LOCK_EX)
        elif not _flock_until(handle.fileno(), deadline, check_interrupt):
            raise HwRunError("замок задания занят; повторите попытку позже")
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def pid_alive(pid: int) -> bool:
    for _ in range(2):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            continue  # исчез между двумя шагами — спросить ядро ещё раз, а не считать живым
        except OSError:
            return True
        return stat.rpartition(")")[2].split()[:1] != ["Z"]
    return True


def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _group_is_ours(pgid: int, leader_start: int | None) -> bool:
    if leader_start is None:
        return False
    found = False
    try:
        if pgid == os.getpgrp() or not group_alive(pgid):
            return False
        try:
            return os.getpgid(pgid) == pgid and start_ticks(pgid) == leader_start
        except ProcessLookupError:
            pass
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                if os.getpgid(int(name)) != pgid:
                    continue
            except ProcessLookupError:
                continue
            fields = Path(f"/proc/{name}/stat").read_bytes().rpartition(b")")[2].split()
            if len(fields) <= STAT_STARTTIME:
                return False
            if int(fields[2]) == pgid:
                found = True
                if int(fields[STAT_STARTTIME]) < leader_start:
                    return False
        try:
            os.getpgid(pgid)
        except ProcessLookupError:
            return found
        return False
    except (OSError, ValueError, UnicodeDecodeError):
        return False


def kill_group(pgid: int, expect_start: int | None = None, proc: subprocess.Popen | None = None) -> bool:
    """SIGTERM the whole group, then SIGKILL whatever is left, grandchildren included."""
    if proc is not None:
        proc.poll()  # reap the leader before checking for orphaned members
    if not _group_is_ours(pgid, expect_start):
        return not group_alive(pgid)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + KILL_GRACE_S
    while time.monotonic() < deadline and group_alive(pgid):
        time.sleep(POLL_S)
    if _group_is_ours(pgid, expect_start):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, signal.SIGKILL)
        return True
    return not group_alive(pgid)


def _kill_group(proc: subprocess.Popen, expect_start: int | None = None) -> None:
    kill_group(proc.pid, expect_start, proc)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=KILL_GRACE_S)


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 1  # cannot tell: do not call it "no output" and kill a possibly healthy agent


def _cancelled(job: Path) -> bool:
    """A status file that is missing or half-written must not stop the supervision loop."""
    try:
        return read_json(job / "status.json").get("state") == "cancelled"
    except (OSError, ValueError):
        return False


def _launch_cancelled(job: Path) -> bool:
    """Разовая проверка перед запуском агента: не отменили ли задание, пока шла подготовка
    (cancel_job пишет «cancelled» поверх «starting»). Прямое чтение под замком задания, а
    не _cancelled: в этом окне статус писали только сам раннер и cancel_job, а _cancelled —
    опрос контроля с толерантностью к полузаписанным файлам наблюдения."""
    try:
        return read_json(job / "status.json").get("state") == "cancelled"
    except (OSError, ValueError):
        return False


# Bounded tree measurement (review of 29.10): the watcher never runs a program inside the
# agent's folder. `git status` executes code through core.fsmonitor, and .gitattributes
# (filter.*.clean) executes more; the working folder is untrusted, so git is gone from the
# watcher. The fingerprint is a plain walk over directory descriptors instead, and the walk
# is bounded; unreadable directories and traversal limits are represented in the hash.
TREE_MAX_ENTRIES = 300_000
TREE_MAX_DEPTH = 64
TREE_DEADLINE_S = 5.0
_PROBE_LOCK = threading.Lock()
_PROBE_THREAD: threading.Thread | None = None


def _tree_fingerprint(root: Path | int, stop: threading.Event | None = None) -> bytes | None:
    """Hash metadata and relative paths, or return None when measurement fails.

    The walk follows no symlink and starts no program: only directory descriptors are used
    (`O_NOFOLLOW` + `dir_fd`), so a folder swapped for a link mid-walk is rejected by the kernel,
    and links, FIFOs and devices count only through their own lstat — never entered. `.git` is
    walked like any other folder (a commit moves `.git/refs`, `.git/logs` and the index), and
    nothing in it is executed. One descriptor per folder, every one closed in `finally`."""
    deadline = time.monotonic() + TREE_DEADLINE_S
    entries = 0
    digest = hashlib.blake2b(digest_size=16)

    def record(path: bytes, st: os.stat_result) -> None:
        digest.update(len(path).to_bytes(8, "big") + path)
        digest.update(f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns};".encode())

    class Deadline(Exception):
        pass

    def check_deadline() -> None:
        if (stop is not None and stop.is_set()) or time.monotonic() > deadline:
            raise Deadline

    def walk(fd: int, depth: int, prefix: bytes) -> bool:
        nonlocal entries
        try:
            names = []
            with os.scandir(fd) as scan:
                for entry in scan:
                    check_deadline()
                    names.append(entry.name)
                    if len(names) > TREE_MAX_ENTRIES - entries:
                        return False
        except OSError:
            digest.update(b"unreadable;" + prefix + b"\0")
            return True
        for name in sorted(names, key=os.fsencode):
            check_deadline()
            if entries >= TREE_MAX_ENTRIES:
                return False
            entries += 1
            path = prefix + b"/" + os.fsencode(name)
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                digest.update(b"unreadable;" + path + b"\0")
                continue
            record(path, st)
            if stat.S_ISDIR(st.st_mode):
                if depth >= TREE_MAX_DEPTH:
                    return False
                try:
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                except OSError:
                    digest.update(b"unreadable;" + path + b"\0")
                    continue
                try:
                    if not walk(child, depth + 1, path):
                        return False
                finally:
                    os.close(child)
        return True

    try:
        fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=root) if isinstance(root, int) else os.open(os.path.realpath(root), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        record(b"", os.fstat(fd))
        if not walk(fd, 0, b""):
            return b""
    except (Deadline, OSError):
        return None
    finally:
        os.close(fd)
    return digest.digest()


def _progress_probe(job: Path, roots: tuple[int | None, int | None | bool], stop: threading.Event) -> tuple:
    """One liveness sample: bounded tree fingerprints of the job folder and, when a working
    folder was given, of the workdir. A None in a tree slot means the
    sample is unknown: it decides nothing on its own, and its time is not idle (see
    _supervise). Without a workdir only the job folder is watched (False is the constant)."""
    return (
        _tree_fingerprint(roots[0], stop) if roots[0] is not None else None,
        _tree_fingerprint(roots[1], stop) if roots[1] is not None and roots[1] is not False else roots[1],
    )


def _supervise(
    proc: subprocess.Popen,
    job: Path,
    timeout_s: float | None,
    start_timeout_s: float,
    stall_timeout_s: float = STALL_TIMEOUT_S,
    workdir: Path | None = None,
    early_output: bool = True,
    expect_start: int | None = None,
    spend_check=None,
) -> tuple[str | None, int | None]:
    """Watch a running agent. A wall clock kills only when a ceiling was passed explicitly
    ("timeout"); by default the agent is stopped only when it stopped moving: no change in job
    output, job folder or workdir tree for stall_timeout_s seconds ("stalled"). The liveness
    Samples run in one daemon thread; the loop still polls for cancellation and timeout.
    Unknown time is excluded from idle for at most one stall threshold at a stretch.
    spend_check() returns a reason to stop a paid job (hermes, issue #1124) or None.
    Returns (kill reason or None, idle seconds when killed as stalled)."""
    global _PROBE_THREAD
    start = time.monotonic()
    def open_root(path: Path) -> int | None:
        try:
            return os.open(os.path.realpath(path), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            return None

    roots = (open_root(job), open_root(workdir) if workdir is not None else False)
    fingerprint = None
    started = False
    last_progress = start
    previous_output = 0
    sampled = start
    unknown_since = None
    next_check = start
    samples = queue.Queue(maxsize=1)
    worker = None
    worker_started = start
    board_pulse = start + 60
    stop = threading.Event()

    def measure(sample_roots: tuple[int | None, int | None | bool]) -> None:
        try:
            samples.put(_progress_probe(job, sample_roots, stop))
        except Exception:
            samples.put((None, None))
        finally:
            for fd in sample_roots:
                if fd is not None and fd is not False:
                    os.close(fd)
    try:
        while proc.poll() is None:
            if _CLI_TERMINATED:
                _kill_group(proc, expect_start)
                return "terminated", None
            if _cancelled(job):
                _kill_group(proc, expect_start)
                return "cancelled", None
            elapsed = time.monotonic() - start
            produced = _size(job / "stdout.txt") + _size(job / "stderr.txt")
            if produced:
                started = True
            if produced > previous_output:
                last_progress = time.monotonic()
            previous_output = produced
            if timeout_s is not None and elapsed > timeout_s:
                _kill_group(proc, expect_start)
                return "timeout", None
            overspent = spend_check() if spend_check is not None else None
            if overspent:
                _kill_group(proc, expect_start)
                return overspent, None
            now = time.monotonic()
            if now >= board_pulse:
                _board_event(job)
                board_pulse = now + 60
            if stall_timeout_s or (early_output and not started):
                current = None
                if worker is not None and not worker.is_alive():
                    current = samples.get_nowait()
                    worker = None
                elif worker is not None and now - worker_started > TREE_DEADLINE_S * 2 and now >= next_check:
                    current = (None, None)
                    next_check = now + PROGRESS_CHECK_S
                elif worker is None and now >= next_check:
                    with _PROBE_LOCK:
                        if _PROBE_THREAD is not None and _PROBE_THREAD.is_alive():
                            current = (b"", b"")
                            next_check = now + PROGRESS_CHECK_S
                if current is not None:
                    if fingerprint is None:
                        fingerprint = [None, None]
                    for i, value in enumerate(current):
                        if value is not None and value != b"":
                            if fingerprint[i] and value != fingerprint[i]:
                                last_progress = now
                                started = True
                            fingerprint[i] = value
                    known = current[0] is not None and current[1] is not None
                    if not known:
                        if unknown_since is None:
                            unknown_since = sampled
                        last_progress += max(0, min(now, unknown_since + stall_timeout_s) - sampled)
                    else:
                        unknown_since = None
                    sampled = now
                if stall_timeout_s and current is not None and now - last_progress > stall_timeout_s:
                    idle = int(now - last_progress)
                    _kill_group(proc, expect_start)
                    return "stalled", idle
                if worker is None and now >= next_check:
                    worker_started = now
                    interval = PROGRESS_CHECK_S if started or not early_output else min(PROGRESS_CHECK_S, max(POLL_S, start_timeout_s / 2))
                    next_check = now + interval
                    with _PROBE_LOCK:
                        if _PROBE_THREAD is None or not _PROBE_THREAD.is_alive():
                            sample_roots = []
                            try:
                                for fd in roots:
                                    sample_roots.append(os.dup(fd) if fd is not None and fd is not False else fd)
                                candidate = threading.Thread(target=measure, args=(tuple(sample_roots),), daemon=True)
                                candidate.start()
                                worker = _PROBE_THREAD = candidate
                                sample_roots = []  # ownership passed to the worker
                            finally:
                                for fd in sample_roots:
                                    if fd is not None and fd is not False:
                                        os.close(fd)
            if early_output and not started and elapsed > start_timeout_s:
                _kill_group(proc, expect_start)
                return "no_start", None
            time.sleep(POLL_S)
        # The leader exited by itself; anything it left in its group is ours and must not outlive
        # the job (audit HWR-A04). kill_group keeps its pid/group fencing for this path too.
        kill_group(proc.pid, expect_start, proc)
        return None, None
    finally:
        stop.set()
        if worker is not None:
            worker.join(timeout=1)
        for fd in roots:
            if fd is not None and fd is not False:
                os.close(fd)


def _record_review_refusal(exc: Exception, plan: dict, task_type: str, work_kind: str | None = None,
                           *, school: str, kit: str = DEFAULT_KIT) -> None:
    """FAIL-03: отказ запуска review (confinement) — запись маршрута в хранилище оценок
    (hw_scores.record_refusal): suggest после отказа обходит связку до первого успешного
    прогона. Reason — только фиксированные слова отказа: детали сообщения (пути, хвост
    вывода пробы с переменными окружения) в хранилище не попадают."""
    if not str(exc).startswith("review refused (confinement"):
        return
    hw_scores.record_refusal(plan["agent"], plan["model_key"], REVIEW_REFUSAL_REASON, task_type, work_kind, school, kit=kit)


@contextlib.contextmanager
def _confinement_refusal_recorded(plan: dict, task_type: str, work_kind: str | None = None,
                                  *, school: str, kit: str = DEFAULT_KIT):
    """FAIL-03: отказ confinement — в хранилище оценок до повторного подъёма исключения;
    прочие отказы и не-отказы проходят без записи."""
    try:
        yield
    except RouteRefusal as exc:
        _record_review_refusal(exc, plan, task_type, work_kind, school=school, kit=kit)
        raise


def _retry_changes_account(job: Path, plan: dict) -> bool:
    """Повтор уходит на другой аккаунт (ключ слота): записанный request.json против плана повтора —
    лестница квоты или шаг вниз сменили provider/quota. Нечитаемый request.json решения не
    задаёт: его прочтёт запуск повтора и откажет, как прежде."""
    try:
        request = read_json(job / "request.json")
    except (OSError, ValueError):
        return False
    return isinstance(request, dict) and provider_slots.request_account(
        request, _legacy_slot_account
    ) != provider_slots.account_key(plan.get("quota"), plan.get("provider"))


def _run_task_once(
    agent_id: str,
    prompt: str,
    *,
    effort: str | None = None,
    model: str | None = None,
    timeout_s: float | None = None,
    start_timeout_s: float = 30,
    slot_wait_s: float = SLOT_WAIT_S,
    stall_timeout_s: float = STALL_TIMEOUT_S,
    workdir: Path | str | None = None,
    write: bool = False,
    task_mode: str | None = None,
    effort_reason: str | None = None,
    task_type: str | None = None,
    kind: str | None = None,
    task_id: str | None = None,
    owner: str | None = None,
    school: str = DEFAULT_SCHOOL,
    kit: str = DEFAULT_KIT,
    kit_reason: str | None = None,
    job: Path | None = None,
    prior_attempts: list | None = None,
    prior_switches: list | None = None,
    prior_continues: int = 0,
    defer_premature: bool = False,
    fast_ok: bool = False,
    replacement_plan: dict | None = None,
    effort_escalated: bool = False,
    effort_proposed: str | None = None,
    post_check: bool = True,
    check_state: dict | None = None,
    plan_only: bool = False,
    reviewed_job_id: str | None = None,
    reviews_author: str | None = None,
    review_risk: list | None = None,
    reviews_author_model: str | None = None,
    review_author_families: list[str] | None = None,
    advisor_source_vendor: str | None = None,
    opus_unavailable: bool = False,
    claude_worker_reason: str | None = None,
    selection: dict | None = None,
    auth_records: list[dict] | None = None,
    auth_now: float | None = None,
) -> dict:
    started = time.time()
    check_identifiers(agent_id, effort)  # before any file operation: nothing unvalidated is echoed
    # Потолок 7200 с — у флага --slot-wait; advise передаёт свой --start-timeout, как и раньше.
    _finite_timeout("--slot-wait", slot_wait_s)
    if school not in SCHOOLS:
        raise HwRunError("неизвестная школа")  # значение не повторяется: может быть секретом
    if kit != DEFAULT_KIT and kit not in kits_table():
        raise HwRunError("неизвестный комплект")  # значение не повторяется: может быть секретом
    reason_problem = _kit_reason_problem(kit_reason)
    if reason_problem is not None:
        # текст причины проверен и у full: явная причина проходит то же правило
        raise HwRunError(f"--kit-reason: {reason_problem}")
    reason_problem = _kit_reason_problem(claude_worker_reason)
    if reason_problem is not None:
        # то же правило текста, что у --kit-reason; значение не повторяется: может быть секретом
        raise HwRunError(f"--claude-worker-reason: {reason_problem}")
    if kit != DEFAULT_KIT and not kit_reason:
        # узкий комплект — только явный выбор оркестратора С ЗАПИСЬЮ причины (ADR 0001)
        raise HwRunError("узкий комплект требует --kit-reason: причина выбора пишется в журнал запуска (docs/adr/0001)")
    task_id, owner = _resolve_task_owner(task_id, owner)  # формат и связка — до любых файлов
    if task_mode not in (None, "review", "implementation"):
        raise HwRunError("task mode must be review or implementation")
    if task_mode == "review" and write:
        raise HwRunError("--write conflicts with review task mode")
    write = write or task_mode == "implementation"
    task_mode = "implementation" if write else "review"
    if kind is not None and kind not in hw_scores.WORK_KINDS:
        raise HwRunError("вид работы должен быть одним из: " + ", ".join(hw_scores.WORK_KINDS))  # значение не повторяется: может быть секретом
    if kind is not None and task_type is None:  # тип лестницы выводится из вида, если тип не задан
        task_type = hw_scores.task_type_of_kind(kind)
    # Заявлен ли вид/тип ревью — до умолчания режима: режим review сам по себе не признак.
    declared_review = kind in ("review", "check") or task_type in ("check", "review")
    if declared_review and task_mode == "implementation":
        # Ревью не запускают правкой: иначе вид review уводил бы в implementation задачу с ролью
        # ревьюера (opencode2 становился ревьюером, записи оценок — с типом review). Ревью идёт
        # в режиме review.
        raise HwRunError("ревью идёт в режиме review: --kind review|check и --task-type review|check "
                         "не сочетаются с --write и --task-mode implementation")
    task_type = hw_scores.normalize_task_type(task_type, task_mode)
    work_kind = kind if kind is not None else hw_scores.work_kind_of_type(task_type)
    if write and workdir is None:
        raise HwRunError("write mode needs an explicit --workdir (never the caller's cwd)")
    # ADR 0004: роль маршрута codex/claude — запрошенного агента до плана и реестра (luna-codex
    # в review отказывает ролью, а не платной моделью), до папки задания, песочницы и запуска.
    check_route_role(agent_id, task_mode, work_kind)
    requested_agent = roster_entry(agent_id)["id"]
    # Roster and prompt size refuse before any folder is created or process started,
    # so the launch-error path below only ever carries a roster-validated id and level.
    # Проверка ревьюера (ADR 0002) неотключаема: задание — ревю правки по ЛЮБОМУ признаку — вид
    # работы review/check, тип check/review (флагом или из вида, даже если другой признак его
    # перекрывает: --kind review --task-type check), флаги автора, риска или модели автора, — и
    # значениями флагов её не снять: пустой автор, модель автора или риск — отказ. Режим review
    # без объявления — не ревю правки автора (исследование, проба, hw_accept.review): правило к
    # нему не относится. Семейства — по реестру моделей (family_of_model) по фактически
    # запускаемой модели ревьюера; автор без названной модели — консервативно все семейства,
    # которые он может запустить (launchable_models); роль — по запускаемой модели, с отдельным
    # требованием роли записи codex/claude (ADR 0004).
    if reviews_author is not None or review_risk or reviews_author_model is not None:
        if task_mode != "review":
            raise HwRunError("--reviews-author, --reviews-author-model и --review-risk относятся только "
                             "к task-mode review")
    try:
        risks = hw_scores.review_risk_gates(review_risk)  # пустое или чужое значение — отказ, значение не повторяется
    except hw_scores.ScoresError as exc:
        raise HwRunError(f"--review-risk: {exc}") from exc
    admission = None
    if review_author_families is not None:
        if task_mode != "review" or any(arg is not None for arg in (
                reviews_author, reviews_author_model, reviewed_job_id, model, replacement_plan, job)):
            raise HwRunError("exact review requires one --agent in review mode, without a model override or legacy author flags")
        supported = hw_scores.review_author_vendors()
        if not review_author_families or any(v not in supported for v in review_author_families):
            raise HwRunError("--review-author-families: author families must be known, nonempty vendor names")
        admission = {"author_families": sorted(set(review_author_families)), "risks": sorted(set(risks)),
                     "opus_unavailable": opus_unavailable}
    elif opus_unavailable:
        raise HwRunError("--opus-unavailable requires --review-author-families")
    if advisor_source_vendor is not None and (task_mode != "review" or kind != "council" or any(
            arg is not None for arg in (admission, review_risk, reviews_author, reviews_author_model,
                                        reviewed_job_id, model, replacement_plan, job))):
        raise HwRunError("exact advisor requires a new council job in review mode without overrides")
    exact_route = admission is not None or advisor_source_vendor is not None
    target_review = None
    if reviewed_job_id is not None and task_mode == "review":
        # --reviews JOB (#671, круги 7–8): флаг объявляет ревю всегда — автор, все его модели и риск
        # правки из квитанции цели (заданные флаги обязаны с ней совпадать); дальше та же проверка
        # ревьюера, что у явного объявления. Режим implementation флаг не объявляет: он отказан в CLI.
        target_review = _review_of_target(
            reviewed_job_id, reviews_author, risks, reviews_author_model)
        reviews_author, risks, reviews_author_model = target_review[:3]
    review_declared = admission is None and task_mode == "review" and (
        reviews_author is not None or reviews_author_model is not None or bool(risks) or declared_review)
    if review_declared and (reviews_author is None or not reviews_author.strip()):
        raise HwRunError("для проверки ревьюера требуется непустой --reviews-author (ADR 0002: ревьюер "
                         "другого семейства, чем автор)")
    if reviews_author_model is not None and not reviews_author_model.strip():
        raise HwRunError("--reviews-author-model не может быть пустым: назовите модель, с которой работал "
                         "автор, или уберите флаг")
    review_check = (target_review if target_review is not None
                    else (reviews_author.strip(), risks, reviews_author_model.strip() if reviews_author_model else None)
                    if review_declared else None)  # нормализованные значения хранятся в request.json
    prior_record = prior_switches[0] if prior_switches else None
    switched = (prior_record["to"] if prior_record["state"] in hw_switch.ACTIVE else None) if prior_record else (
        hw_switch.confirmed_key(job) if job is not None else None)
    adopt = False
    if prior_record and not switched:
        model, replacement_plan = prior_record["from"], None
    if switched and switched != model:
        model, replacement_plan, adopt = switched, None, True  # слово владельца сильнее автоподбора
    if plan_only or exact_route:
        # exact-допуск (--review-author-families) рисков не носит в review_check — они объявлены
        # флагом --review-risk и попадают в admission; для выбора модели это тот же рискованного
        # ревью признак: поднятая версия не запускается вовсе — умолчание models.yaml (PR-4a)
        plan = resolve_plan(agent_id, model, effort, fast_ok=fast_ok, task_mode=task_mode,
                            effort_reason=effort_reason, proposed=effort_proposed, adopt=adopt,
                            confirmed_only=_risk_review(review_check) or bool(risks), work_kind=work_kind)
        if admission is not None:
            hw_scores.check_exact_reviewer(plan, admission["author_families"], admission["risks"], opus_unavailable,
                                           head=_head_info(Path(workdir or "."))[0])
            if not plan_only and hw_scores._reviewer_quota_refusal(plan):
                raise HwRunError("exact reviewer unavailable: quota blocked; no substitution")
        if advisor_source_vendor is not None:
            _check_advisor_route(plan, advisor_source_vendor)
            if not plan_only and (reason := hw_scores._reviewer_quota_refusal(plan)):
                raise HwRunError(reason)
    else:
        # блок мог появиться между выбором замены и её запуском (#733)
        if replacement_plan is not None and (reason := _monthly_quota_block_reason(replacement_plan)):
            raise HwRunError(f"замена не запущена: {reason}")
        plan = (_live_plan(replacement_plan, task_type, task_mode, review=review_check,
                           auth_records=auth_records, auth_now=auth_now) if replacement_plan is not None
                else _task_plan(agent_id, model, effort, task_type, task_mode, fast_ok, effort_reason,
                                proposed=effort_proposed, adopt=adopt, review=review_check,
                                auth_records=auth_records, auth_now=auth_now, work_kind=work_kind))
    agent_id = plan["agent"]
    if agent_id != requested_agent:
        check_route_role(agent_id, task_mode, work_kind)  # замена (месяц, лестница, повтор): та же роль
    substitution = _substitution_fields(plan)
    effort = plan["requested_effort"]  # the roster default counts as a request and is verified
    effort_source = plan.get("effort_source")
    chosen_reason = plan.get("effort_reason")
    # Квитанция выбора связки: auto — кандидат подбора и фактический запуск (мог заменить
    # лимит или явный уровень), явный --agent — без кандидата; пишется в request.json один
    # раз, итог собирает её заново из записи фактических запусков, статус переносит
    # единой записью (ревью #797, круг 3).
    selection = _completed_selection(selection, task_type, plan, effort)
    exe = plan["cli"]
    new_job = job is None
    job_id = f"job-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}" if new_job else job.name
    # Промпт и предупреждения — до песочницы и рабочей папки, как в прежнем запуске.
    prepared = _prepare_launch(plan, prompt, school, task_mode, emit=not plan_only, kit=kit)
    if review_check is not None:
        # Проверка ревьюера по риску и семейству автора (ADR 0002): отказ до папки задания,
        # песочницы и запуска (ScoresError — тот же отказ, что у roster); проверяется итоговый
        # план (подмена и --model меняют модель) — правило не обойти. Автоповтор ловит отказ
        # в _run_task: итоговая квитанция, задание не висит.
        _check_review_plan(agent_id, review_check, plan)
    # Роль запускаемой модели (владелец 30.11) — до песочницы, папки задания и процесса, в плане
    # (--plan-only) и в запуске: итоговый план (после --model, подмены и смены), тот же предикат,
    # что у подсказки и подмены.
    _check_route(plan, task_type, task_mode, work_kind)
    if exe == "hermes" and not plan_only:
        # нет ключа — агент недоступен с понятной причиной, замена идёт дальше (issue #1124);
        # отказ до песочницы, папки задания и брони
        reason = hermes_key_reason()
        if reason is not None:
            raise HermesRefused(reason)
    prepare_s: dict[str, float] | None = None
    if write or plan_only:
        tools = ()
    else:
        prepare_s = {}
        prepare_started = time.monotonic()
        probe = time.monotonic()
        with _confinement_refusal_recorded(plan, task_type, work_kind, school=school, kit=kit), _route_refusal():
            tools = require_sandbox()
        prepare_s["probe"] = round(time.monotonic() - probe, 3)
    try:
        if workdir is not None:
            # Реальный путь (#741): песочница биндит разрешённые папки репозитория (bwrap_prefix),
            # а симлинк в пути задания внутри неё не существует — codex умирал с "No such file
            # or directory" ещё до чтения промпта.
            # Резолюция одна и строгая, по пути как задан (ревью #741, круг 3): пара «resolve(),
            # потом is_dir() исходного пути» жила в двух системных вызовах — параллельная
            # подготовка worktree, создав «stale → repo/sub» между ними, пропускала проверку
            # («stale/..» уже существует), а запись шла в ранее вычисленный родитель. Strict
            # resolve поднимает несуществующий путь сам (включая «stale/..» без «stale») — это
            # отказ «not a folder»; после резолюции исходный путь повторно не резолвится, дальше
            # везде только resolved (cwd, журнал, бинды песочницы). OSError без имени файла —
            # окружение (удалённый cwd у относительного пути): прежний записанный launch_error.
            try:
                resolved = Path(workdir).resolve(strict=True)
            except OSError as exc:
                if exc.filename is None:
                    raise
                raise HwRunError("workdir is not a folder") from exc
            if not resolved.is_dir():
                raise HwRunError("workdir is not a folder")
            cwd = resolved
        elif plan_only:
            try:
                cwd = Path.cwd()
            except OSError:
                cwd = jobs_root() / "_workspace"
        else:
            cwd = default_workdir()
    except OSError as exc:
        if plan_only:
            raise
        return _launch_failed(
            job if job is not None else jobs_root() / job_id, job_id=job_id, agent_id=agent_id,
            effort=effort, started=started, exc=exc, school=school, work_kind=work_kind,
            task_id=task_id, owner=owner, kit=kit, kit_reason=kit_reason, selection=selection,
        )
    if plan_only and workdir is not None and not cwd.is_dir():
        raise HwRunError("workdir is not a folder")
    if not plan_only and job is None:
        job = jobs_root() / job_id
    final_path = _codex_final_path(job, task_mode) if exe == "codex" and job is not None else None
    launch = plan_launch(
        plan, prompt, school=school, task_mode=task_mode, task_type=task_type, workdir=cwd,
        timeout_s=timeout_s, stall_timeout_s=stall_timeout_s, start_timeout_s=start_timeout_s,
        slot_wait_s=slot_wait_s,
        task_id=task_id, owner=owner, work_kind=work_kind, prepared=prepared, kit=kit,
        kit_reason=kit_reason, review=review_check, admission=admission, advisor_source_vendor=advisor_source_vendor,
        claude_worker_reason=claude_worker_reason, final_path=final_path,
    )
    if target_review is not None:
        launch["journal"]["reviewed_job_id"] = reviewed_job_id
    launch["journal"]["selection"] = selection
    if plan_only:
        # ADR 0004: воркер claude — та же проверка (причина, доля), без замка: план ничего не запускает
        share = check_claude_worker(plan, task_mode, claude_worker_reason)
        if share is not None:
            launch["claude_worker_share"] = share
        if workdir is not None and not write:
            # План и запуск согласованы (#755, остаток #741): план явного --workdir гонит ту же
            # монтажную проверку refuse_unsafe_workdir, что запуск в bwrap_prefix, тем же
            # предикатом и с той же причиной: отказ плана означает отказ запуска. Режим правки
            # песочницы не ведёт — проверки там нет, и план её не гонит. Без явного --workdir
            # план пути хранилища заданий не касается (тест-контракт review_pick), запуск
            # проверяет свою папку сам; triple (cwd, None, cwd) — подмножество папок запуска
            # (top, common, cwd): шире запуска план не откажет. shortcut: подпапка репозитория
            # с HOME между toplevel и cwd ловится только запуском; без _git_dirs — план не
            # стартует процессов (контракт --plan-only).
            refuse_unsafe_workdir(cwd, None, cwd)
        return launch
    warnings = launch["warnings"]
    effort = launch["journal"]["requested_effort"]
    effort_source = launch["journal"]["effort_source"]
    chosen_reason = launch["journal"].get("effort_reason")
    full_prompt = launch["preamble"] + worker_task_text(prompt, task_mode)  # RPC не использует защиту позиционного argv
    if not cwd.is_dir():
        raise HwRunError("workdir is not a folder")
    child_env = dict(launch["env_overlay"])
    if exe == "codex" and task_mode == "implementation" and os.environ.get("CODEX_HOME"):
        child_env["CODEX_HOME"] = os.environ["CODEX_HOME"]
    child_env["HW_RUN_JOB_ID"] = job_id  # аудит П7: ребёнок (гейты, CI) пишет ожидание слота с job_id
    label = _journal_label()  # возврат 1: метка — поле журнала, не задача
    notes: list[str] = []
    with _confinement_refusal_recorded(plan, task_type, work_kind, school=school, kit=kit):
        refuse_broad_workdir(cwd)  # до замка и до обходов: широкий каталог — отказ с подсказкой
    # Снимок рабочей папки до запуска: только implementation и только git (детектор пустого
    # завершения). Ошибка git снимок делает None и выключает детектор, задание не ломая.
    snapshot_before = _git_snapshot(cwd) if task_mode == "implementation" else None
    # Снимок для пометок после задания (#1373): содержимое на старте, включая тесты и
    # незакоммиченное; один на задание — повтор получает снимок первой попытки через
    # check_state, как и эталон объявленной проверки.
    if check_state is None:
        check_state = {}
    if task_mode == "implementation" and "marks_pre" not in check_state:
        try:
            check_state["marks_pre"] = _marks_before(cwd)
        except Exception:  # noqa: BLE001 — снимок пометок не может ломать запуск задания
            check_state["marks_pre"] = None
    # Снимок объявленной проверки (текст объявления и эталон её файлов) — до запуска
    # исполнителя и только в памяти: после него git рабочей папки эталоном не служит.
    # Повтор получает снимок первой попытки через check_state.
    if task_mode == "implementation" and post_check and "pre" not in check_state:
        try:
            check_state["pre"] = hw_check.snapshot(cwd, _git_read)
        except Exception:  # noqa: BLE001 — без снимка проверка честно вернёт error
            check_state["pre"] = None
    limit_status_before = _git_read(cwd, "status", "--porcelain", "--ignored")
    # --revs-only returns an empty string for an unborn HEAD, not a git failure.
    limit_head_before = _git_read(cwd, "rev-parse", "--revs-only", "HEAD")
    # Снимок HEAD/ветки — параллельно со стартом (возврат 2 Codex): раньше здесь стоял
    # синхронный _head_info и медленный git сдвигал старт до 2 с; теперь поток.
    head = _HeadShot(cwd)  # аудит П7: журнал задания — SHA и ветка; живой к финализации
    argv = launch["argv"]  # --plan-only shows the same argv with a placeholder job path for Codex.
    # HW_RUN_PI_ONESHOT=1 возвращает разовый режим; команда без --mode тоже идёт разово, а не падает
    rpc = exe == "pi" and not hw_switch.oneshot() and "--mode" in argv[:-1]
    if rpc:
        argv = hw_switch.rpc_argv(argv)  # промпт уходит в stdin, а не в argv
    confinement = launch["journal"]["confinement"]  # одно решение — в плане запуска
    wrap: list[str] = []
    # Ожидание слота — перед каждым запуском агента: новый старт и повтор, сменивший аккаунт
    # (лестница квоты, шаг вниз меняют provider/quota), идут одним порядком замков (review Codex #679).
    slot_wait = new_job or _retry_changes_account(job, plan)
    slot_waited = 0.0  # очередь за слотом: не время модели, в elapsed_s и срок задания не входит

    def _worked() -> float:
        """Время задания без очереди за слотом — единственный источник elapsed_s после ожидания."""
        return round(max(0.0, time.time() - started - slot_waited), 2)

    claude_worker = exe == "claude" and task_mode == "implementation"
    lock_start = slot_wait or task_mode == "implementation"
    prior_starts = [[attempt["agent"], attempt["started_at"]] for attempt in (prior_attempts or [])
                    if task_mode == "implementation" and attempt.get("started_at") is not None]
    spend_watch = None
    try:
        # Пути с ожиданием слота (новый старт и повтор, сменивший аккаунт) держат общий
        # замок задач только на коротких секциях: долгая подготовка (bwrap_prefix, квитанция,
        # command.json) идёт без замка — иначе сосед в другой папке ждёт TASKS_LOCK_WAIT_S
        # и получает «замок задач занят» (#704 запись 4; возврат 2 Codex по a10023cf). Новый
        # старт берёт замок на критическую секцию «проверка задачи/папки + mkdir + запись
        # starting»: после неё задание видно list_jobs/_busy_task_or_folder. Повтор, сменивший
        # аккаунт, проверки занятости не имеет и до ожидания слота замок не берёт вовсе.
        # Перед ожиданием слота замок берётся снова: счёт слотов, запуск и публикация running
        # — одна критическая секция; отпускается он сразу после публикации running
        # (status.json виден hw-run list): supervise часами держать нельзя, а сбой после
        # замка оставляет полноценную пару статус+квитанция, которую восстанавливает
        # существующая логика list. Пауза между счётами слотов — без замка (_slot_sleep).
        # Повтор implementation на том же аккаунте не ждёт слот, но публикует старт под тем же замком.
        with contextlib.ExitStack() as setup:
            if new_job:  # повтор, сменивший аккаунт, замок в начале не берёт: подготовка без замка
                setup.enter_context(tasks_lock())
            try:
                private_directory(jobs_root())
                if new_job:
                    # ADR 0004: воркер claude — причина и проспективная доля под замком задач, до
                    # проверки занятости и папки задания: одновременные запуски видят друг друга.
                    check_claude_worker(plan, task_mode, claude_worker_reason)
                    busy = _busy_task_or_folder(
                        task_id=task_id, owner=owner, task_mode=task_mode, workdir=cwd
                    )
                    if busy is not None:
                        raise TaskOwnerRefused(busy)
                    job.mkdir(mode=0o700)
                    # Квитанция request.json пишется первой и один раз, до публикации starting:
                    # восстановление после гибели раннера в окне starting находит selection в
                    # request.json (ревью #797, п.3), а соседний старт сравнивает папки по
                    # request.json (дефект 30.11: подготовка обзора 14 с давала соседу ложный
                    # отказ «не читается запрос»). При повторе промпт живёт в
                    # attempt-1/retry_prompt.md — повтор квитанцию request.json не трогает.
                    write_json(job / "request.json", launch["journal"])  # поля журнала — из плана запуска
                    # Задание видно с создания каталога, до долгой подготовки (bwrap, квитанция):
                    # плагин привязывает его по runner_pid сразу после публикации. Читатели
                    # понимают «starting»: живой раннер — занято, мёртвый — lost (runner_gone).
                    _write_job_status(
                        job,
                        {
                            "state": "starting", "reason": None, "rc": None, "started_at": started,
                            "runner_pid": os.getpid(), "runner_start": start_ticks(os.getpid()),
                            "task_id": task_id, "owner": owner, "agent": agent_id,
                            "workdir": str(cwd), "task_mode": task_mode,
                            **_school_fields(launch["journal"]),
                            "kit": launch["journal"]["kit"],
                            "kit_reason": launch["journal"]["kit_reason"],
                            "head_start": head.start_fields(limit_head_before)[0],
                            "branch": head.start_fields(limit_head_before)[1], "label": label,
                            "work_kind": work_kind,
                        },
                        selection,
                    )
                    # Замок отпущен: задание видно по «starting» с живым раннером, долгая
                    # подготовка ниже не задерживает соседние запуски; обратно замок берётся
                    # перед ожиданием слота (для нового старта slot_wait всегда верен).
                    setup.close()
                if tools:
                    with _confinement_refusal_recorded(plan, task_type, work_kind, school=school, kit=kit):
                        wrap = bwrap_prefix(tools, exe, cwd, job, child_env, timings=prepare_s)
                    prepare_s["total"] = round(time.monotonic() - prepare_started, 3)
                if exe == "hermes":
                    # свой чистый HERMES_HOME задания и пустой HERMES_MANAGED_DIR (issue #1124):
                    # ~/.hermes и /etc/hermes не читаются и не пишутся; env попадает и в command.json
                    child_env.update(_hermes_job_env(job, timeout_s, launch["hermes_limits"]))
                quota_log = list(dict.fromkeys(plan.get('limit_skips', []) +
                                              [w for w in warnings if w.startswith('limits:')]))
                if quota_log:
                    with private_file(job / 'limits.log', exclusive=False) as log:
                        log.write(('\n'.join(quota_log) + '\n').encode())
                    for message in quota_log:
                        print(message, file=sys.stderr)
                if substitution:
                    origin = substitution["substituted_from"]["agent"]
                    print(f"hw-run: {origin} недоступна ({substitution['substitution_reason']}), запускаю {agent_id}",
                          file=sys.stderr)
                    append_job_event(job, {"job_id": job_id, "agent": agent_id, "model_key": plan["model_key"],
                                           "mode": task_mode, "status": "ok", "reason": "model_substitution",
                                           **_school_fields(launch["journal"])})
                if not new_job:
                    # Повтор и замена: request.json показывает решение итоговой модели, не
                    # первой попытки (provider/quota — аккаунт итоговой связки: по ним счёт
                    # слотов видит задание), а квитанция выбора selection не меняется —
                    # attempts/final в неё дописывает только запись фактических запусков,
                    # несостоявшийся повтор в request.json не попадает (ревью #797, пп. 2 и 4).
                    with job_lock(job):
                        request = read_json(job / "request.json")
                        journal = launch["journal"]
                        request.update(substitution, warnings=journal.get("warnings") or [], **{key: journal[key] for key in (
                            "agent", "model_key", "resolved_model_id", "requested_effort", "effort",
                            "native_effort_token", "effort_source", "effort_reason", "effort_named",
                            "provider", "quota")})
                        if prior_starts:
                            request["prior_starts"] = prior_starts
                        write_json(job / "request.json", request)
                write_json(
                    job / "command.json",
                    {
                        # The prompt lives once, in request.json; argv always ends with it.
                        "argv": argv if rpc else [*argv[:-1], f"<prompt: {len(argv[-1])} chars, see request.json>"],
                        **({"prompt_via": f"rpc stdin: {len(full_prompt)} chars, see request.json"} if rpc else {}),
                        "sandbox": wrap,  # empty for implementation; a review runs as `sandbox + argv`
                        "cwd": str(cwd),
                        "stdin": "rpc-pipe" if rpc else "/dev/null",
                        "env": child_env,
                    },
                )
                out = private_file(job / "stdout.txt")
                err = private_file(job / "stderr.txt")
            except OSError as exc:
                if job.is_dir():
                    with job_lock(job):
                        return _launch_failed(
                            job, job_id=job_id, agent_id=agent_id, effort=effort, started=started,
                            exc=exc, school=school, work_kind=work_kind, task_id=task_id, owner=owner,
                            kit=kit, kit_reason=kit_reason, selection=selection,
                        )
                return _launch_failed(
                    job, job_id=job_id, agent_id=agent_id, effort=effort, started=started,
                    exc=exc, school=school, work_kind=work_kind, task_id=task_id, owner=owner,
                    kit=kit, kit_reason=kit_reason, selection=selection,
                )
            if lock_start:
                # После подготовки: счёт слотов, проверка доли и публикация старта под одним замком.
                setup.enter_context(tasks_lock())
            if slot_wait:
                def _slot_sleep(step: float) -> None:
                    """Пауза ожидания слота — вне замка задач: на время паузы замок отпущен (запуск
                    другого провайдера стартует, а не получает «замок задач занят» — регресс
                    переноса #679), после паузы взят снова; пересчёт слотов в wait_for_slot идёт
                    уже под ним, и счёт с запуском остаются одной критической секцией. Провайдер
                    без предела сюда не попадает — замок не отпускается ни разу."""
                    setup.close()  # в стеке к этому моменту только tasks_lock
                    try:
                        _provider_slot_sleep(step)
                    finally:
                        setup.enter_context(tasks_lock())

                def _slot_status_write(path: Path, data: dict) -> None:
                    """Ожидание слота пишет status.json той же единой записью статуса
                    (ревью #797, п.1), прочие файлы — как есть."""
                    if path == job / "status.json":
                        _write_job_status(job, data)
                    else:
                        write_json(path, data)

                slot_started = time.monotonic()
                slot = provider_slots.wait_for_slot(
                    provider_slots.account_key(plan.get("quota"), plan.get("provider")),
                    job,
                    job_id,
                    slot_wait_s,
                    cancelled=lambda: _cancelled(job) or _launch_cancelled(job),
                    sleep=_slot_sleep,
                    list_jobs=list_jobs,
                    jobs_root=jobs_root,
                    read_json=read_json,
                    write_json=_slot_status_write,
                    legacy_account=_legacy_slot_account,
                    status_lock=lambda: job_lock(job),
                    log=_provider_slot_log,
                )
                if slot.get("waited_s"):
                    slot_waited = time.monotonic() - slot_started
                if not slot.get("ok"):
                    if slot.get("reason") == "provider_slot_timeout":
                        waited = round(slot.get("waited_s") or 0.0, 1)
                        busy = f"{slot.get('concurrent_at_start')}/{slot.get('limit')}"
                        wait_flag = "--slot-wait" if advisor_source_vendor is None else "--start-timeout"
                        print(f"hw-run: слот аккаунта {slot.get('account')} не освободился за "
                              f"{waited} с (занято {busy}): подождите дольше ({wait_flag}) "
                              f"или возьмите другую связку", file=sys.stderr)
                    failed = {
                        "job_id": job_id,
                        "job_dir": str(job),
                        "task_id": task_id,
                        "owner": owner,
                        "agent": agent_id,
                        "effort": effort,
                        "school": school, "preset": school,
                        "work_kind": work_kind,
                        "rc": None,
                        "elapsed_s": _worked(),
                        "answer": "",
                        "status": "failed",
                        "reason": slot.get("reason") or "provider_slot_timeout",
                        "stderr_tail": "",
                        **{k: slot[k] for k in ("account", "limit", "concurrent_at_start", "waited_s")
                           if k in slot},
                        **({"attempts": prior_attempts} if prior_attempts else {}),  # повтор не начался
                    }
                    failed = write_result(job, failed)  # квитанция выбора доезжает и в ответ вызывающему
                    with job_lock(job):
                        # тайм-аут слота и отмена в ожидании пишут статус той же единой
                        # записью: квитанция выбора не стирается (ревью #797, п.1)
                        _write_job_status(
                            job,
                            {
                                "state": "cancelled" if failed["reason"] == "cancelled" else "failed",
                                "reason": failed["reason"],
                                "task_id": task_id,
                                "owner": owner,
                                "school": school, "preset": school,
                                **({"started_at": started, "rc": None} if new_job else {}),
                                **({"attempts": prior_attempts} if prior_attempts else {}),
                            },
                            failed.get("selection"),
                        )
                    append_job_event(job, failed)
                    return failed
                if slot.get("waited_s"):
                    append_job_event(job, {
                        "job_id": job_id,
                        "agent": agent_id,
                        "school": school, "preset": school,
                        "status": "ok",
                        "reason": "provider_slot_wait",
                        "provider": plan.get("provider"),
                        "account": slot.get("account"),
                        "waited_s": slot["waited_s"],
                        "concurrent_at_start": slot.get("concurrent_at_start"),
                        "limit": slot.get("limit"),
                    })
            driver = None
            with out, err:
                crash: BaseException | None = None
                idle_s: int | None = None
                with job_lock(job):  # и новый старт: отмена из «starting» и публикация running — под одним замком
                    cancelled_result = None
                    if not new_job and _cancelled(job):
                        cancelled_result = read_json(job / "attempt-1" / "result.json")
                        cancelled_result.pop("stop_unconfirmed", None)
                        cancelled_result.update(status="failed", reason="cancelled", attempts=prior_attempts,
                                                **_school_fields(cancelled_result))
                    elif new_job and _launch_cancelled(job):
                        # Отмена из «starting» победила подготовку: агент не запускается, задание
                        # получает конечную пару «отменено» — как отмена между попытками повтора.
                        cancelled_result = {
                            "job_id": job_id, "job_dir": str(job),
                            "task_id": task_id, "owner": owner,
                            "agent": agent_id, "effort": effort, "school": school, "preset": school,
                            "kit": kit, "kit_reason": kit_reason, "work_kind": work_kind,
                            "rc": None, "elapsed_s": _worked(),
                            "answer": "", "status": "failed", "reason": "cancelled",
                            "stderr_tail": "",
                        }
                    if cancelled_result is not None:
                        cancelled_result = write_result(job, cancelled_result)
                        with contextlib.suppress(OSError):
                            _write_job_status(job, {"state": "cancelled", "reason": "cancelled",
                                                   "task_id": task_id, "owner": owner,
                                                   "school": school, "preset": school,
                                                   **({"started_at": started, "rc": None} if new_job else {})},
                                              cancelled_result.get("selection") or selection)
                        append_job_event(job, cancelled_result)  # отмена перед запуском — тоже итог задания
                        return cancelled_result
                    if claude_worker:
                        # После ожидания слота замок уже взят снова; предыдущие попытки видны в снимке.
                        check_claude_worker(plan, task_mode, claude_worker_reason)
                    launch_environment = launch_env(wrap, child_env, cwd)
                    try:
                        _refuse_foreign_board_claim(task_id, _effective_job_owner(job, owner), prompt)
                    except HwRunError as exc:
                        failed = {
                            "job_id": job_id, "job_dir": str(job), "task_id": task_id,
                            "owner": _effective_job_owner(job, owner),
                            "agent": agent_id, "mode": task_mode, "work_kind": work_kind,
                            "school": school, "preset": school, "status": "failed",
                            "reason": "board_claim_conflict", "detail": str(exc), "rc": None,
                            "elapsed_s": _worked(), "answer": "",
                            **({"attempts": prior_attempts} if prior_attempts else {}),
                        }
                        failed = write_result(job, failed)
                        _write_job_status(job, {"state": "failed", "reason": failed["reason"],
                                                "task_id": task_id, "owner": failed.get("owner"),
                                                "agent": agent_id, "school": school}, failed.get("selection"))
                        append_job_event(job, failed)
                        return failed
                    spend_watch = None
                    try:
                        if final_path is not None and not new_job:
                            # Retries reuse the job path; only the new child may supply its answer.
                            with _open_directory_without_links(final_path.parent) as dir_fd:
                                with contextlib.suppress(FileNotFoundError):
                                    os.unlink(final_path.name, dir_fd=dir_fd)
                        if exe == "hermes":
                            # Деньги до запуска под замком (issue #1124): потрачено + брони идущих
                            # + бронь этого ≤ потолка месяца, иначе отказ; осиротевшие брони
                            # (задание исчезло или раннер погиб) списываются полностью
                            # Надзор создаётся до запуска: его сбой не должен оставить живой Hermes.
                            if _CLI_TERMINATED:
                                raise HwRunError("hw-run останавливают: платный запуск не начат")
                            try:
                                planned_argv = list(argv)
                                _hermes_key_refresh(argv)
                                if argv != planned_argv:  # запись о запуске называет ту папку ключа, что в деле
                                    at = argv.index("--source") + 1
                                    record = read_json(job / "command.json")
                                    record["argv"][at] = argv[at]
                                    write_json(job / "command.json", record)
                                spend_guard = _HermesSpendGuard(job, plan["resolved_model_id"], launch["hermes_limits"])
                                with _defer_sigint():
                                    spend_watch = _SpendWatch(spend_guard)
                            except (spend_cap.SpendError, RuntimeError) as exc:
                                raise HermesRefused(f"надзор за расходом не запущен: {exc}") from None
                        # Ctrl+C ждёт записи о каждом действии — брони, потом процесса: иначе бронь или живой
                        # Hermes остались бы без хозяина. Нажали во время брони — запуска уже нет.
                        if exe == "hermes":
                            with _defer_sigint():
                                try:
                                    spend_cap.admission(plan["resolved_model_id"], job_id,
                                                         conf=spend_guard.conf, stale=_hermes_stale_job)
                                    spend_watch.reserved = True
                                except spend_cap.SpendError as exc:
                                    raise HermesRefused(str(exc)) from None  # надзор закроет _hermes_abort
                        mark_fds = (spend_watch.mark_fd.fileno(),) if exe == "hermes" else ()
                        with _defer_sigint() if exe == "hermes" else contextlib.nullcontext():
                            proc = subprocess.Popen(
                                [*wrap, *(_bound_to_parent(_marked_start(argv, *mark_fds)) if mark_fds else argv)],
                                pass_fds=mark_fds, stdin=subprocess.PIPE if rpc else subprocess.DEVNULL, stdout=out, stderr=err,
                                cwd=cwd, env=launch_environment, start_new_session=True,
                            )
                            if exe == "hermes":
                                spend_watch.watch(proc)
                    except OSError as exc:
                        if spend_watch is not None:
                            _hermes_abort(job_id, plan, spend_guard, spend_watch)
                        return _launch_failed(
                            job, job_id=job_id, agent_id=agent_id, effort=effort,
                            started=started, slot_waited=slot_waited, exc=exc, school=school, work_kind=work_kind,
                            task_id=task_id, owner=owner, kit=kit, kit_reason=kit_reason,
                            auto_continues=prior_continues, selection=selection,
                        )
                    started_at = time.time()
                    launched_mono = time.monotonic()  # срок автопродолжения — от запуска процесса
                    pid_start = start_ticks(proc.pid)
                    try:
                        # запуск состоялся: связка попадает в запись фактических запусков —
                        # повторы, не дошедшие до Popen, в квитанцию не попадают (ревью #797,
                        # пп. 2 и 4). Причина — итог предыдущей попытки (для первой — None).
                        _record_launch(job, {"agent": agent_id, "model": plan["model_key"],
                                             "effort": effort,
                                             "reason": prior_attempts[-1].get("reason") if prior_attempts else None})
                        _write_job_status(
                            job,
                            {
                                "state": "running", "pid": proc.pid, "pid_start": pid_start,
                                "runner_pid": os.getpid(), "runner_start": start_ticks(os.getpid()),
                                "task_id": task_id,
                                "owner": owner,
                                "school": school, "preset": school,
                                "kit": kit,
                                "kit_reason": kit_reason,
                                "work_kind": work_kind,
                                "agent": agent_id,
                                "started_at": started_at,
                                "head_start": head.start_fields(limit_head_before)[0],
                            "branch": head.start_fields(limit_head_before)[1], "label": label,
                                **({"rpc": True, "model_key": plan["model_key"]} if rpc else {}),
                                **({"attempts": prior_attempts} if prior_attempts else {}),
                            },
                            selection,
                        )
                    except BaseException:
                        _kill_group(proc, pid_start)
                        raise
                    common = (_git_read(cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir') or '').strip()
                    _board_event(job, start={
                        'repo': str(Path(common).parent) if common else str(cwd),
                        'branch': (_git_read(cwd, 'branch', '--show-current') or '').strip(),
                        'worktree': str(cwd), 'task': task_id or '',
                        'owner': owner or 'hw-run:unattributed',
                    })
                if lock_start:
                    setup.close()  # running опубликован: конкуренты теперь увидят запуск
                if rpc:
                    def on_switch(record, records, *, job=job, job_id=job_id, agent_id=agent_id, task_mode=task_mode):
                        with job_lock(job):
                            current = read_json(job / "status.json")
                            if current.get("state") == "running":
                                fields = {"switches": records, "model_key": (
                                    record["to"] if record["state"] in hw_switch.ACTIVE else record["from"])}
                                _write_job_status(job, {**current, **fields})
                        append_job_event(job, {"job_id": job_id, "agent": agent_id, "model_key": (
                                                record["to"] if record["state"] in hw_switch.ACTIVE else record["from"]),
                                                "mode": task_mode, "status": "ok", "reason": "model_switch",
                                                "switch_state": record["state"]})
                    def switch_plan(key):
                        if exact_route:
                            raise HwRunError("exact reviewer or advisor cannot be switched")
                        return _switch_plan(agent_id, key, named=plan.get("human_effort"),
                                            reason=plan.get("effort_reason_in"), task_mode=task_mode, review=review_check)

                    def on_continue(count, key, *, job=job, job_id=job_id, agent_id=agent_id, task_mode=task_mode):
                        # след автопродолжения: событие задания и счётчик в живом статусе
                        with job_lock(job):
                            current = read_json(job / "status.json")
                            if current.get("state") == "running":
                                _write_job_status(job, {**current, "auto_continues": count})
                        append_job_event(job, {"job_id": job_id, "agent": agent_id, "model_key": key,
                                               "mode": task_mode, "status": "ok", "reason": "auto_continue",
                                               "auto_continue": count})

                    continue_deadline = None if timeout_s is None else launched_mono + timeout_s

                    def may_continue(send, *, job=job, deadline=continue_deadline):
                        # Проверка и запись под замком задания: cancel пишет cancelled под тем же
                        # замком, поэтому отмена не вклинится между ними. Отказ: отмена, сигнал
                        # CLI, срок задания; статус, который не прочитать, — исключение и тоже отказ.
                        with job_lock(job, deadline=time.monotonic() + 5):
                            if read_json(job / "status.json").get("state") != "running":
                                return
                            if _CLI_TERMINATED or (deadline is not None and time.monotonic() >= deadline):
                                return
                            send()

                    driver = hw_switch.Driver(proc, job, full_prompt, plan["model_key"], on_switch, switch_plan,
                                              inherited_record=prior_record, task_mode=task_mode,
                                              on_continue=on_continue, may_continue=may_continue,
                                              continues_used=prior_continues)
                    driver.start()
                try:
                    early = exe not in NO_EARLY_OUTPUT
                    kill_reason, idle_s = _supervise(
                        proc, job, timeout_s, start_timeout_s,
                        stall_timeout_s=stall_timeout_s, workdir=cwd, early_output=early, expect_start=pid_start,
                        spend_check=spend_watch if exe == "hermes" else None,
                    )
                except BaseException as exc:  # never leave a live agent behind a dead supervisor
                    _kill_group(proc, pid_start)
                    crash = exc
                    kill_reason = "internal_error" if isinstance(exc, Exception) else "interrupted"
                if exe == "hermes":
                    spend_reason = spend_watch.finish()  # всегда: после него базу читает только итог
                    kill_reason = kill_reason or spend_reason
                # Снимок SHA после ребёнка — параллельно финализации (возврат 2): git
                # отвечает, пока идут classify/проверки, а не после них.
                head_end_shot = _HeadShot(cwd)
        finished = driver.finish() if driver is not None else {"switches": [], "plans": {},
                                                                "final_key": plan["model_key"], "incomplete": False}
        switches = finished["switches"]
        auto_continues = prior_continues + (finished.get("auto_continues") or 0)  # на всё задание
        if auto_continues:
            notes.append(f"незаконченный исполнитель продолжен в том же сеансе: {auto_continues}")
        if finished.get("incomplete_reported"):
            notes.append(f"исполнитель сообщил о незаконченной задаче (продолжений: {auto_continues})")
        if finished["incomplete"]:  # поток чтения не успел дочитать хвост журнала смен
            notes.append("журнал смен дочитан не до конца: история замен может быть неполной")
        final_plan = plan
        final_key = finished["final_key"]  # итог и ключ из одного снимка Driver.finish
        if final_key != plan["model_key"]:  # итог и проверка относятся к модели, на которой шёл последний ход
            stored = finished["plans"].get(final_key) or {}
            if stored.get("efforts") is not None and "human_effort" in stored:
                final_plan = {**plan, **stored, "model_key": stored.get("model_key", final_key)}
            else:
                try:
                    final_plan = resolve_plan(
                        agent_id, final_key, plan.get("human_effort"),
                        effort_reason=plan.get("effort_reason_in"), task_mode=task_mode,
                        fast_ok=fast_ok, adopt=True, work_kind=work_kind)
                except HwRunError:
                    final_plan = {**plan, **{k: stored[k] for k in ("provider", "quota", "quota_key", "resolved_model_id") if k in stored},
                                  "model_key": final_key}
            tail = plan_launch(
                final_plan, prompt, school=school, task_mode=task_mode, task_type=task_type, workdir=cwd,
                timeout_s=timeout_s, stall_timeout_s=stall_timeout_s, start_timeout_s=start_timeout_s,
                slot_wait_s=slot_wait_s,
                task_id=task_id, owner=owner, work_kind=work_kind, prepared=prepared, kit=kit, review=review_check)
            journal = tail["journal"]
            effort = journal["requested_effort"]
            effort_source = journal["effort_source"]
            chosen_reason = journal.get("effort_reason")
            final_plan = {**final_plan, "model_key": journal["model_key"],
                          "resolved_model_id": journal["resolved_model_id"],
                          "requested_effort": effort, "native_effort_token": journal["native_effort_token"],
                          "effort_source": effort_source}
            with contextlib.suppress(OSError, ValueError), job_lock(job):
                request = read_json(job / "request.json")
                request.update({key: journal[key] for key in (
                    "model_key", "resolved_model_id", "requested_effort", "effort",
                    "native_effort_token", "effort_source", "effort_reason", "effort_named")})
                write_json(job / "request.json", request)
        if _CLI_TERMINATED:
            kill_reason = "terminated"
        if _cancelled(job):
            kill_reason = "cancelled"  # cancel_job may kill the group before our next poll
        output = []
        incomplete_output = False
        for name in ("stdout.txt", "stderr.txt"):
            limit = PROOF_STDOUT_LIMIT_BYTES if name == "stdout.txt" else hw_scores.STDOUT_LIMIT_BYTES
            try:
                handle, _ = hw_scores._read_small(job / name, limit)
                with handle:
                    data = handle.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("output exceeds limit")
                output.append(data.decode("utf-8", errors="replace"))
                del data
            except (OSError, ValueError):
                output.append("")
                incomplete_output = True
        stdout, stderr = output
        sample_out, sample_err = stdout, stderr
        if kill_reason == "no_start":
            # Решение «не стартовал» принято именно потому, что к моменту убийства в
            # stdout/stderr не было ни байта: всё, что появилось после, — эхо собственной
            # остановки (job-20261121T155952: в журнал образцом ошибки попало одно слово
            # «Terminated» от умирающего процесса). Образец = состояние до убийства — пустой,
            # тогда все no_start дедуплицируются в одну подпись, а ночной цикл пропускает
            # пустые образцы по своему правилу. Полный stderr/stdout остаются в файлах
            # задания, а исходный stdout не замещается: им же пользуется остановка opencode2.
            sample_out = sample_err = ""
        interrupted_session, session_alive, stop_failed = False, False, False
        # FAIL-06 holds for implementation only: a review runs `--standalone`, its private server lives in
        # the sandbox's PID namespace and ends with the run, so the shared service has no session to stop.
        shared_service = exe == "opencode2" and "--standalone" not in argv
        if shared_service and (kill_reason or proc.returncode != 0):
            failure = _interrupt_opencode2(stdout, argv[0], launch_environment, cwd)
            interrupted_session, stop_failed = True, bool(failure)
            session_alive = stop_failed and bool(kill_reason)
            if failure:
                notes.append(failure)
        if final_path is not None:
            sample_out = _codex_stdout_with_fallback(sample_out, final_path)
        # hermes едет под префиксом hw-secrets (ключ): программа разбора — сам exe
        verdict = classify(exe, proc.returncode, sample_out, sample_err,
                           kill_reason or ("incomplete" if incomplete_output else None), provider=final_plan["provider"])
        if exe == "hermes":
            if sample_err.rstrip().rpartition("\n")[2].startswith("hw-secrets: "):
                # последним сказал hw-secrets: ключа он не дал, Hermes не запускался — папка ни при чём
                verdict = {**verdict, "reason": "key_unavailable"}
            _hermes_key_rest(argv, verdict["reason"], job_id)
            if verdict["reason"] == "auth":
                # Отвергнут один ключ, а не агент: "auth" в журнале исключил бы Hermes из замен
                # (auth_excluded) и при рабочем втором ключе. Паузу держит папка ключа.
                verdict = {**verdict, "reason": "key_rejected"}
            # Модель, сессия и деньги — из state.db попытки. На пределе ходов Hermes завершается с
            # кодом 0 и прощальным текстом: это незаконченная работа, а не успех.
            usage, spend = _hermes_close(job_id, plan, spend_guard, spend_watch,
                                         clean=kill_reason is None and proc.returncode == 0)
            if verdict["status"] == "ok" and usage and usage["calls"] >= spend_guard.conf["limits"]["max_turns"]:
                verdict = {**verdict, "status": "failed", "reason": "turn_limit"}
            verdict = {**verdict, "reported_model": usage and usage["model"], "session_id": usage and usage["session_id"],
                       "hermes_spend": spend}
        # REVIEW_LAST_MESSAGE: a reviewer sometimes writes its full answer twice
        # (job-20261211T000912-761fdf). A review keeps the last message only when every earlier
        # one is itself a full answer with the same head word and SHA
        # (hw_verdict.review_last_message); any other earlier text keeps the whole glued answer.
        # Any other task keeps all of it (a report may span several messages).
        last_answer = verdict.pop("last_message_answer", None)
        earlier_messages = verdict.pop("earlier_messages", None)
        if task_mode == "review" and last_answer is not None:  # the check runs only for a review
            last_answer = hw_verdict.review_last_message(last_answer, earlier_messages)
            if last_answer is not None:
                verdict = {**verdict, "answer": last_answer}
        if (exe == "pi" and verdict.get("session_id") is None and "--no-session" in argv
                and isinstance(job_id, str) and _HW_RUN_JOB_ID_RE.fullmatch(job_id)):
            verdict = {**verdict, "session_id": job_id}
        if incomplete_output:
            verdict["complete"] = False
        if finished["incomplete"]:  # итог смен не проверен до конца: явный отказ, а не успех
            verdict = {**verdict, "status": "failed", "reason": "model_unverified"}
        for item in switches:
            if item.get("storage_failed") or (item.get("state") == hw_switch.UNVERIFIED
                                               and (item.get("unverified_cause") == "turn"
                                                    or item.get("from_turn") is not None)):
                verdict = {**verdict, "status": "failed", "reason": "model_unverified"}
                break
            if item.get("state") == hw_switch.MISMATCH:  # ход после подтверждённой смены назвал чужую модель
                verdict = {**verdict, "status": "failed", "reason": "model_mismatch"}
                notes.append("после смены на " + item["to"] + " ход прошёл на другой модели")
                break
        if verdict.get('reason') == 'limit':
            try:
                live_limits.mark_result(verdict, agent_id, final_plan.get('quota'),
                                        live_limits.snapshot(cache=False), REPO_ROOT)
            except (OSError, ValueError, RuntimeError):
                warnings.append('limits: auto-mark unavailable')
        if verdict.get("limit_date_invalid"):
            append_job_event(job, {"job_id": job_id, "agent": agent_id, "model_key": plan["model_key"],
                                   "mode": task_mode, "status": "failed", "reason": "limit_date_invalid"})
        if verdict.get("limit_reset_at") or verdict.get("limit_reset_date"):
            import datetime
            if verdict.get("limit_reset_at"):
                reset = datetime.datetime.fromisoformat(verdict["limit_reset_at"])
            else:
                reset = datetime.date.fromisoformat(verdict["limit_reset_date"])
            hw_limits.remember(final_plan["quota_key"], reset, job_id)
            verdict["limit_retry_safe"] = (
                proc.returncode != 0 and not verdict.get("answer") and verdict.get("limit_no_tools", False)
                and limit_head_before is not None and limit_status_before is not None
                and limit_head_before == _git_read(cwd, "rev-parse", "--revs-only", "HEAD")
                and limit_status_before == _git_read(cwd, "status", "--porcelain", "--ignored")
            )
        if verdict.get("reason") == "workspace_untrusted":
            verdict = {**verdict, "hint": cursor_trust_hint(cwd)}
        if verdict.get("reason") == "rate_limited":
            hint = (provider_slots.RATE_LIMIT_1302_JUNIOR_HINT if verdict.get("rate_limit_code") == "1302"
                    else RATE_LIMIT_HINT)
            verdict = {**verdict, "hint": hint}
            provider = final_plan.get("provider")
            if verdict.get("rate_limit_code") == "1302" and isinstance(provider, str):
                concurrent = provider_slots.running_on_account(
                    provider_slots.account_key(final_plan.get("quota"), provider),
                    exclude_job=job_id, list_jobs=list_jobs, jobs_root=jobs_root,
                    read_json=read_json, legacy_account=_legacy_slot_account,
                ) + 1
                verdict["rate_limit_1302_concurrent"] = concurrent
        reached_ok = verdict["status"] == "ok"  # исходный ok: модель дошла до финала
        if task_mode == "implementation" and snapshot_before is not None and verdict["status"] == "ok":
            demote = _premature_or_blocked(verdict, snapshot_before, cwd, _worked())
            if demote:
                # частичная работа — отдельный статус partial (не ok и не failed),
                # автоповтора нет; пустой финал и честный блокер остаются failed
                verdict = {**verdict,
                           "status": "partial" if demote == "self_reported_partial" else "failed",
                           "reason": demote}
        # matt без правки документов подхода — предупреждение в итог, статус не меняется
        # (опыт 31.10: исполнитель без человека не пишет спеку сам, координатор должен видеть это).
        if (school == "matt" and task_mode == "implementation" and snapshot_before is not None
                and verdict["status"] == "ok" and not _school_docs_touched(snapshot_before, cwd)):
            warnings.append("preset_docs_missing")
        final_elapsed = _worked()
        # SHA до старта; поток снимка начала давно ответил или не ответит — не ждём (возврат 5):
        # в финализации одно ожидание — снимок конца, не дольше 2,5 с
        head_start, branch = head.start_fields(limit_head_before)
        head_end = head_end_shot.value()[0]  # аудит П7: SHA после задания — видно, коммитил ли агент
        # Объявленная проверка после задания-правки:
        # итог кладётся в result["check"], статус задания и reason НЕ меняются; время
        # проверки не попадает в elapsed_s — по нему считается скорость модели.
        check: dict | None = None
        if task_mode == "implementation" and verdict["status"] == "ok":
            if not post_check:
                # --no-check: вызывающий проверяет сам и время проверки в свой срок не закладывал
                # (ночной цикл). В итоге честное skipped, а не молчание.
                check = {"status": "skipped"}
            else:
                try:
                    # SIGTERM раннеру (_CLI_TERMINATED) прерывает проверку так же, как отмена задания
                    check = hw_check.run(cwd, check_state.get("pre"), git_read=_git_read,
                                         env=launch_env(wrap, child_env, cwd),
                                         log_path=job / "check.log",
                                         cancelled=lambda: _CLI_TERMINATED or _cancelled(job))
                except Exception as exc:  # noqa: BLE001 — проверка исход задания не меняет никогда
                    check = {"status": "error", "why": type(exc).__name__}
                if check["status"] in ("red", "timeout"):
                    warnings.append("checks_red")
                # Найдено отличие или файл проверки нельзя сверить (слишком большой,
                # не читается): green тогда не подтверждение — предупреждение, статус не меняется
                if check.get("declaration_changed") is True or check.get("checkers_changed") is True:
                    warnings.append("check_files_changed")
                # Сверить файлы проверки с базой не удалось (None): green тоже не подтверждение
                elif check.get("status") == "green" and any(
                        key in check and check[key] is None
                        for key in ("declaration_changed", "checkers_changed")):
                    warnings.append("check_files_unverified")
        # Пометки после задания-правки (#1373): удалённые тесты/функции, skip/xfail и
        # похожие на секрет строки — сравнение со снимком на старте. Исход задания и код
        # выхода не меняют никогда; сбой самой проверки — честное «не проверено» с причиной.
        marks = None
        if task_mode == "implementation":
            try:
                marks = _task_marks(check_state.get("marks_pre"), cwd)
            except Exception as exc:  # noqa: BLE001 — пометка исход задания не меняет никогда
                marks = {"status": "not_checked", "why": f"сбой проверки ({type(exc).__name__})"}
        # История попыток: при повторе первая живёт в attempt-1, свой итог дописывается,
        # если повтор тоже кончился отказом или блокером.
        attempts = list(prior_attempts) if prior_attempts else []
        if attempts and verdict.get("reason") in ("premature_finish", "blocked", "limit", "rate_limited"):
            attempts.append({"n": len(attempts) + 1, "reason": verdict["reason"],
                             "elapsed_s": final_elapsed, "answer_head": (verdict.get("answer") or "")[:200],
                             "agent": agent_id, "model_key": plan["model_key"], "effort": effort,
                             **({"effort_escalated": True} if effort_escalated else {})})
        proofs: dict = {}
        # Сверка модели и для partial от self_reported_partial: модель работала и дошла до
        # финала (job-20261215T202918-a57989 шёл в ревью без доказательства). Провал сверки
        # даёт failed — не лучше partial; само понижение и его причина не меняются.
        if reached_ok and verdict["status"] in ("ok", "partial"):
            # set_model не меняет --thinking. Уровень итоговой модели записан в квитанцию,
            # но со старым запуском его не сверяем — как и раньше, после смены.
            proof_plan = {
                **final_plan,
                "task_mode": task_mode,
                "switched": bool(switches),
                "exact_review": exact_route,
                **({"requested_effort": None} if switches else {}),
            }
            verdict, proofs = verify_runtime(proof_plan, verdict, child_env, cwd, wrap, job / "overlay")
        elif verdict["status"] == "failed" and not proofs:
            # Отмена или провал после того, как агент работал (#978): наблюдённые модели — из
            # собственного сохранившегося stdout задания, тем же сборщиком, что у живого разбора;
            # ничего не наблюдено — доказательство остаётся пустым, hw-review отказывает.
            proofs = retained_execution_proof(exe, job)
        contract = effort_contract(
            effort, final_plan.get("native_effort_token"),
            proofs.get("observed_effort", verdict.get("reported_thinking")))
        if switches:
            contract["effort_match"] = None  # уровень после смены модели не сверяется с заявленным
        if exe in ("cursor-agent", "agy") and effort is not None:
            # The level is part of the model id: observed_effort is a hw-run level read from the
            # program's own output, so it is compared with the request, not with the id.
            observed = proofs.get("observed_effort")
            contract.update(
                observed_effort=observed, effort_match=None if observed is None else observed == effort
            )
        unverified = sorted({item["to"] for item in switches if item.get("state") == hw_switch.UNVERIFIED})
        if unverified:  # смена отправлена, но хода с целью не было: итог отнесён к прежней модели
            notes.append("смена на " + ", ".join(unverified) + " не подтверждена ходом: итог отнесён к прежней модели")
        all_notes = sorted({*notes, *verdict.pop("notes", [])})
        result = {
            "job_id": job_id,
            "job_dir": str(job),
            "agent": agent_id,
            "started_at": started_at,
            **({"prior_starts": prior_starts} if prior_starts else {}),
            **substitution,
            "requested_model": plan["requested_model"],
            "model_key": final_plan["model_key"],
            "resolved_model_id": final_plan["resolved_model_id"],
            **({"switched_from": switches[0]["from"], "model_switches": switches} if switches else {}),
            **({"model_switch_unverified": unverified} if unverified else {}),
            **({"model_switch_incomplete": True} if finished["incomplete"] else {}),
            **({"auto_continues": auto_continues} if auto_continues else {}),
            **({"incomplete_reported": True} if finished.get("incomplete_reported") else {}),
            "effort": effort,
            "effort_source": effort_source,
            "effort_reason": chosen_reason,
            "human_effort": plan.get("human_effort"),
            "effort_reason_in": plan.get("effort_reason_in"),
            **({"effort_escalated": True} if effort_escalated else {}),
            **contract,
            "mode": task_mode,
            "task_type": task_type,
            "work_kind": work_kind,
            "task_id": task_id,
            "owner": owner,
            "school": school, "preset": school,  # preset — прежнее имя школы (переходный период)
            "preamble_bytes": launch["preamble_bytes"],
            "kit": kit,  # комплект запуска: виден в итоговой квитанции и в записи хранилища оценок
            "kit_reason": kit_reason,  # причина узкого комплекта рядом с ним (ADR 0001)
            "selection": selection,  # квитанция выбора: attempts/final допишет write_result из записи запусков
            "confinement": confinement,  # what limits the run, not only the intent
            "sandbox_prepare_s": prepare_s,  # SPD-02: стадии подготовки review; implementation — null
            "timeout_s": timeout_s,
            "stall_timeout_s": stall_timeout_s,
            "workdir": str(cwd),
            "repo": launch["journal"]["repo"],
            "head_start": head_start,
            "head_end": head_end,
            "branch": branch,
            "label": label,
            "rc": proc.returncode,
            "elapsed_s": final_elapsed,
            **({"slot_waited_s": round(slot_waited, 2)} if slot_waited else {}),
            "tools_used": {},
            **verdict,
            "task_id": task_id,
            "owner": owner,
            "answer_verdict": _answer_verdict(verdict.get("answer")),
            **({"runtime_proof": proofs} if proofs else {}),
            **({"review_admission": admission} if admission is not None else {}),
            **({"journal_hashes": _job_journal_hashes(job)} if task_mode == "review" else {}),
            **({"attempts": attempts} if attempts else {}),
            **({"notes": all_notes} if all_notes else {}),
            **({"warnings": warnings} if warnings else {}),
            **({"check": check} if check is not None else {}),
            **({"marks": marks} if marks is not None else {}),
            **({"error": type(crash).__name__} if crash is not None else {}),
            **({"idle_s": idle_s} if kill_reason == "stalled" else {}),
            "stderr_tail": hw_events.scrub_secrets(sample_err.strip())[-300:],
        }
        # Reuse the score scan before publishing the attempt receipt. Deferred retries used no
        # score scan, so their native usage is unavailable rather than read on every report.
        reported_output = None
        result["native_usage"] = None
        if not (defer_premature and _deferred_receipt(result)):
            try:
                reported_output, result["native_usage"] = hw_scores.collect_run_usage(job, argv)
                if exe == "codex" and "--json" in argv:
                    # stdout корня не содержит расход дочерних сессий: они в rollout-файлах,
                    # домашняя папка та же, что у сверки модели (CODEX_HOME или overlay ревью)
                    result["native_usage"] = _codex_child_usage(
                        result["native_usage"], _codex_sessions_home(child_env, wrap, job, cwd),
                        verdict.get("session_id"), started, time.time())
            except Exception as exc:  # noqa: BLE001 — keep the legacy score scan on telemetry failure
                print(f"hw-run warning: расход не измерен ({type(exc).__name__})", file=sys.stderr)
        # One terminal transition under the lock: a cancel that arrived before this point wins in
        # result.json, status.json and the exit code alike; one after it finds a finished job and
        # changes nothing (audit HWR-A05).
        with job_lock(job):
            if _cancelled(job):
                result = {**result, "status": "failed", "reason": "cancelled"}
                if shared_service and not interrupted_session:
                    failure = _interrupt_opencode2(stdout, argv[0], launch_environment, cwd)
                    stop_failed = bool(failure)
                    if failure:
                        result.setdefault("notes", []).append(failure)
                session_alive = stop_failed
            if result["reason"] != "stalled":
                result.pop("idle_s", None)
            if defer_premature and _deferred_receipt(result):
                # отложенный итог пишет _finish_first_attempt: ему нужен и признак остановки (#527)
                return {**result, "stop_unconfirmed": session_alive} if stop_failed else result
            if reviewed_job_id and task_mode == "review":
                result = {**result, **hw_scores.record_review_verdict(reviewed_job_id, result)}
            result = write_result(job, result)
            _write_job_status(
                job,
                {
                    "state": "cancelled"
                    if result["reason"] == "cancelled"
                    else result["status"].replace("ok", "done"),
                    "pid": proc.pid,
                    "rc": proc.returncode,
                    "reason": result["reason"],
                    "task_id": result.get("task_id"),
                    "owner": result.get("owner"),
                    "school": school, "preset": school,
                    "kit": kit,
                    "kit_reason": kit_reason,
                    "timeout_s": timeout_s,
                    "stall_timeout_s": stall_timeout_s,
                    "head_start": result.get("head_start"),
                    "head_end": result.get("head_end"),
                    "branch": result.get("branch"),
                    "label": result.get("label"),
                    **({"idle_s": result["idle_s"]} if "idle_s" in result else {}),
                    # сессия общего сервиса opencode2 не подтвердила остановку: она ещё может писать (#527)
                    **({"survivors_unverified": True} if session_alive else {}),
                    **({"attempts": attempts} if attempts else {}),
                    **({"model_key": final_plan["model_key"], "switches": switches} if switches else {}),
                    **({"auto_continues": auto_continues} if auto_continues else {}),
                    "agent": agent_id,
                    "started_at": started_at,
                    "finished_at": time.time(),
                    "duration_s": result["elapsed_s"],
                },
                result.get("selection"),
            )
        hw_scores.record_run(result, cwd, task_type, reported_output=reported_output)  # сбой записи не меняет результат
        append_job_event(job, result)  # то же правило для журнала событий
        if crash is not None and not isinstance(crash, Exception):
            raise crash  # Ctrl-C and exit requests still stop the runner, after the agent is gone
        return result
    except BaseException:
        if spend_watch is not None:  # до обычного итога не дошли: деньги закрываются здесь (issue #1139)
            with _defer_sigint():
                _hermes_abort(job_id, plan, spend_guard, spend_watch)
        # Отказ/сбой нового старта после создания каталога задания не оставляет его без
        # status.json (дефект 11.11); у опубликованного задания статус уже есть — ничего не делаем.
        _abandoned_new_job(job, sys.exc_info()[1], new_job=new_job, job_id=job_id,
                           agent_id=agent_id, effort=effort, started=started, slot_waited=slot_waited,
                           task_id=task_id, owner=owner, school=school, work_kind=work_kind,
                           kit=kit, kit_reason=kit_reason, selection=selection)
        raise
    finally:
        if (job / 'result.json').is_file():
            with contextlib.suppress(OSError, ValueError):
                if read_json(job / 'status.json').get('state') != 'running':
                    _board_event(job, close=True)
        drop_layers(job)


# --- runtime proof helpers (local CLI reads, not model calls) ----------------------------------


def _stdout_of(argv: list[str], env: dict[str, str], cwd: Path | str | None) -> str:
    """stdout of a local CLI read through a FILE. cursor-agent and opencode2 cut their output at
    8 KiB when stdout is a pipe (the process exits before the pipe is drained; live 28.10), so a
    long model catalog or session export arrived incomplete."""
    with tempfile.TemporaryFile() as out:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.DEVNULL,
            timeout=PROOF_TIMEOUT_S,
            cwd=cwd,
            env=env,
            check=False,
        )
        if proc.returncode:
            raise ValueError(f"native CLI read failed (exit {proc.returncode})")
        out.seek(0)
        body = out.read(hw_scores.STDOUT_LIMIT_BYTES + 1)
        if len(body) > hw_scores.STDOUT_LIMIT_BYTES:
            raise ValueError("native CLI proof exceeds output limit")
        return body.decode("utf-8", errors="replace")


def _parse_opencode_export(text: str, *, strict: bool = False) -> dict:
    if not strict:
        if "{" not in text:
            return {}
        body, _end = json.JSONDecoder().raw_decode(text, text.index("{"))
        return body
    lead = text.lstrip()
    if not lead.startswith("{"):
        raise ValueError("OpenCode export is empty or not JSON")
    body, end = json.JSONDecoder().raw_decode(lead)
    tail = lead[end:]
    if tail.strip() and not _OPENCODE_EXPORT_TAIL_RE.fullmatch(tail):
        raise ValueError("OpenCode export has trailing garbage")
    return body


def _export(
    argv: list[str], child_env: dict[str, str], cwd: Path | str | None = None, wrap: list[str] = (),
    *, strict: bool = False,
) -> dict:
    text = _stdout_of(
        [*wrap, *argv], launch_env(wrap, child_env, cwd), cwd
    )
    return _parse_opencode_export(text, strict=strict)


def _opencode_assistant_model(info: dict) -> tuple[str | None, str | None, str | None]:
    """(provider, model, variant) of one assistant generation, or None parts when the message
    carries none. Flat providerID/modelID and the nested `model` object (OpenCode 2.4.1) must
    name the same provider and model when both exist; a disagreement is a refusal, never a
    best guess. The variant may come from either field of the agreed model."""
    nested = info.get("model") if isinstance(info.get("model"), dict) else {}
    provider, model = info.get("providerID"), info.get("modelID")
    flat_provider = isinstance(provider, str) and bool(provider)
    flat_model = isinstance(model, str) and bool(model)
    nested_provider = nested.get("providerID")
    nested_model = nested.get("id")
    if flat_provider or flat_model:
        if nested_provider is not None and flat_provider and provider != nested_provider:
            raise ValueError("OpenCode assistant model fields disagree")
        if nested_model is not None and flat_model and model != nested_model:
            raise ValueError("OpenCode assistant model fields disagree")
        if nested_provider is not None and nested_model is not None and (flat_provider, flat_model) != (True, True):
            raise ValueError("OpenCode assistant model fields disagree")
        provider = provider if flat_provider else nested_provider
        model = model if flat_model else nested_model
    else:
        provider, model = nested_provider, nested_model
    flat_variant = info.get("variant") if isinstance(info.get("variant"), str) else None
    nested_variant = nested.get("variant") if isinstance(nested.get("variant"), str) else None
    if flat_variant is not None and nested_variant is not None and flat_variant != nested_variant:
        raise ValueError("OpenCode assistant model fields disagree")
    variant = flat_variant if flat_variant is not None else nested_variant
    return (provider if isinstance(provider, str) else None,
            model if isinstance(model, str) else None,
            variant)


# Flat export message types of OpenCode 2.4.1 that a hw-run session may carry. A `compaction`
# (an automatic summary of a long session) is written by a model and names it like an assistant
# message, so its model is observed like a generation's; the answer (its model and level) is
# still decided by the `assistant` messages only, and at least one must exist. `system`
# (tool-list notices) and `synthetic` (output of a finished background shell, metadata.source
# "shell", or «the server restarted, continue», metadata {"notice": "restart"}) are written by
# OpenCode itself and prove nothing; one that names a model is refused. A `synthetic` with source
# "subagent" carries words of a model this export does not name: it stays a refusal.
# Any other type (shell, agent-switched, model-switched, ...) stays a refusal.
OPENCODE_GENERATIONS = ("assistant", "compaction")
OPENCODE_MESSAGE_TYPES = ("user", "idle", "system", "synthetic", *OPENCODE_GENERATIONS)


def _opencode_message_kind(message: dict) -> str:
    """Known flat export message types (OpenCode 2.4.1 session export)."""
    if not isinstance(message, dict):
        raise ValueError("OpenCode export has an unrecognized or foreign message")
    msg_type = message.get("type")
    if msg_type in ("system", "synthetic"):
        if any(key in message for key in ("model", "modelID", "providerID", "variant")):
            raise ValueError(f"OpenCode export has a {msg_type} message that names a model")
        metadata = message.get("metadata")
        if msg_type == "synthetic" and metadata != {"notice": "restart"} and not (
                isinstance(metadata, dict) and metadata.get("source") == "shell"):
            source = metadata.get("source") if isinstance(metadata, dict) else None
            shown = re.sub(r"[^A-Za-z0-9_-]", "?", source[:40]) if isinstance(source, str) else "none"
            raise ValueError(f"OpenCode export has a synthetic message that is not shell output (source {shown})")
    if isinstance(msg_type, str) and msg_type in OPENCODE_MESSAGE_TYPES:
        return msg_type
    # the type goes into runtime_proof.error_message: the next refusal names its cause
    shown = re.sub(r"[^A-Za-z0-9_-]", "?", msg_type[:40]) if isinstance(msg_type, str) else type(msg_type).__name__
    raise ValueError(f"OpenCode export has an unrecognized or foreign message (type {shown})")


def _opencode_refuse_foreign_session_id(message: dict, session: str) -> None:
    """2.4.1 omits per-message session ids; any present sessionID must match the export session."""
    wrap_sid = message.get("sessionID")
    info = message.get("info")
    info_sid = info.get("sessionID") if isinstance(info, dict) else None
    if wrap_sid is not None and info_sid is not None and wrap_sid != info_sid:
        raise ValueError("OpenCode export has an unrecognized or foreign message")
    for sid in (wrap_sid, info_sid):
        if sid is not None and sid != session:
            raise ValueError("OpenCode export has an unrecognized or foreign message")


def _opencode_proof(export: dict, session: str) -> dict:
    """The generating messages decide; the session header model is a default, never proof of
    the generation (OpenCode 2.4.1 reports model and level on flat type=assistant messages).
    The export must be for this run's session: info.id binds it in every mode, as in review."""
    info = export.get("info") if isinstance(export.get("info"), dict) else {}
    if info.get("id") != session:
        raise ValueError("OpenCode export is not for the completed native session")
    observed_models: list[str] = []
    observed_providers: list[str] = []
    last: dict = {}

    def _note(provider_id, model_id):
        if isinstance(provider_id, str) and provider_id and provider_id not in observed_providers:
            observed_providers.append(provider_id)
        if isinstance(provider_id, str) and isinstance(model_id, str) and provider_id and model_id:
            full = f"{provider_id}/{model_id}"
            if full not in observed_models:
                observed_models.append(full)

    for message in export.get("messages") or []:
        kind = _opencode_message_kind(message)
        if kind not in OPENCODE_GENERATIONS:
            continue
        provider, model, variant = _opencode_assistant_model(message)
        _note(provider, model)
        if kind != "assistant":
            continue  # a summary's model is observed; the answer's model and level come from assistant
        last = {"providerID": provider, "modelID": model, "variant": variant}
        if "agent" in message:
            last["agent"] = message.get("agent")
    if last.get("providerID") and last.get("modelID") and last.get("variant") is None:
        default = (export.get("info") or {}).get("model") or {}
        if (last["providerID"], last["modelID"]) == (default.get("providerID"), default.get("id")):
            # the session header variant is effort evidence for its default model, never model proof
            variant = default.get("variant")
            last["variant"] = variant if isinstance(variant, str) else None
    model_name = (f"{last['providerID']}/{last['modelID']}"
                  if last.get("providerID") and last.get("modelID") else None)
    return {
        "model": model_name,
        "variant": last.get("variant"),
        "agent": last.get("agent"),
        "observed_models": observed_models,
        "observed_providers": observed_providers,
    }


def _opencode_native_review(export: dict, session: str) -> dict:
    # The session model is a default. Only assistant generations prove execution.
    info = export["info"]
    if info.get("id") != session or not isinstance(export.get("messages"), list):
        raise ValueError("OpenCode export is not for the completed native session")
    models, providers, answers, variant = [], [], [], None
    for message in export["messages"]:
        _opencode_refuse_foreign_session_id(message, session)
        kind = _opencode_message_kind(message)
        if kind not in OPENCODE_GENERATIONS:
            continue
        provider, model, item_variant = _opencode_assistant_model(message)
        if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", value)
               for value in (provider, model)):
            raise ValueError("OpenCode assistant model is missing")
        providers.append(provider)
        models.append(f"{provider}/{model}")
        if kind == "assistant":  # a summary never decides the answer's model or level
            answers.append(f"{provider}/{model}")
            variant = item_variant
    if not answers:
        raise ValueError("OpenCode export has no assistant generations")
    default = info.get("model") or {}
    if variant is None and answers[-1] == f"{default.get('providerID')}/{default.get('id')}":
        variant = default.get("variant")  # session effort, never model evidence
    return {"model": answers[-1], "variant": variant, "agent": None, "generations": answers,
            "observed_models": list(dict.fromkeys(models)), "observed_providers": list(dict.fromkeys(providers))}


def _protobuf_varint(blob: bytes, pos: int) -> tuple[int, int] | None:
    """(value, next position) of one varint; None when the bytes end or the varint is absurd."""
    value = shift = 0
    while pos < len(blob) and shift <= 56:
        byte = blob[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
    return None


def _protobuf_fields(blob: bytes) -> list[tuple[int, int, int | bytes]] | None:
    """Decode one protobuf message into (field, wire type, value); None when the bytes are not
    a message. Values are ints for varints and bytes for the other wire types. agy's
    conversation rows are an undocumented format, so the wire format is walked by hand."""
    fields: list[tuple[int, int, int | bytes]] = []
    pos = 0
    while pos < len(blob):
        head = _protobuf_varint(blob, pos)
        if head is None:
            return None
        key, pos = head
        field, wt = key >> 3, key & 7
        if field == 0 or wt not in (0, 1, 2, 5):
            return None
        if wt == 0:
            read = _protobuf_varint(blob, pos)
            if read is None:
                return None
            fields.append((field, wt, read[0]))
            pos = read[1]
        elif wt == 2:
            read = _protobuf_varint(blob, pos)
            if read is None:
                return None
            length, pos = read
            if pos + length > len(blob):
                return None
            fields.append((field, wt, blob[pos:pos + length]))
            pos += length
        else:
            size = 8 if wt == 1 else 4
            if pos + size > len(blob):
                return None
            fields.append((field, wt, blob[pos:pos + size]))
            pos += size
    return fields


def _agy_generation_models(blob: bytes) -> tuple[set[str], bool]:
    """(models, has_setup) of one gen_metadata row: the model ids at the generation-setup entry
    (field 3 -> subfield 28) and whether the row carries that entry at all. The sibling fields
    hold prompt text, tool descriptions and the helper-model catalog — model-like strings there
    are never evidence (live 03.12: a whole-blob scan read several models from one row)."""
    models: set[str] = set()
    has_setup = False
    for field, wt, value in _protobuf_fields(blob) or []:
        if field != AGY_GEN_SETUP_FIELD or wt != 2 or not isinstance(value, bytes):
            continue
        has_setup = True
        for sub, swt, subvalue in _protobuf_fields(value) or []:
            if sub == AGY_GEN_MODEL_FIELD and swt == 2 and isinstance(subvalue, bytes):
                try:
                    text = subvalue.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if re.fullmatch(r"[A-Za-z0-9._-]+", text):
                    models.add(text)
    return models, has_setup


def _agy_model_rows(conversation_id: str | None, layer: Path | None, *, overlay_only=False,
                    probe_home: Path | None = None):
    """One observation set per gen_metadata row that carries the generation-setup entry. The
    model id is decoded from the protobuf field, never from a text scan of the row and never
    from `steps` (prompt/answer)."""
    if not isinstance(conversation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", conversation_id):
        return []
    if probe_home is not None:
        root = probe_home / ".gemini" / "antigravity-cli" / "conversations"
    else:
        root = Path(os.environ.get("HW_RUN_AGY_DB_DIR", DEFAULT_AGY_DB_DIR))
    db = root / f"{conversation_id}.db"
    if probe_home is not None:
        for path in (db, db.with_suffix(".db-wal"), db.with_suffix(".db-shm")):
            if path.resolve() != path or (path.exists() and not path.is_file()):
                return []
    elif layer is not None:
        upper = layer / "0" / "upper" / "antigravity-cli" / "conversations" / db.name
        if overlay_only or upper.exists():
            db = upper
    elif overlay_only:
        return []
    if not db.is_file() or (overlay_only and db.resolve() != db):
        return []
    rows = []
    con = sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True)
    try:
        con.execute("PRAGMA trusted_schema=OFF")
        tables = {
            row[0] for row in con.execute("select name from sqlite_master where type='table'")
        }
        if "gen_metadata" not in tables:
            return []
        for (raw,) in con.execute("select data from `gen_metadata`"):  # fixed allow-list name
            if not isinstance(raw, bytes):
                continue
            models, has_setup = _agy_generation_models(raw)
            if has_setup:
                rows.append(models)
    finally:
        con.close()
    return rows


def _agy_models_found(conversation_id: str | None, layer: Path | None = None) -> set[str]:
    return set().union(*_agy_model_rows(conversation_id, layer))


def _observed_level(tokens: set[str], efforts: dict) -> str | None:
    """The one hw-run level whose token is among `tokens`; none or several is no observation."""
    levels = {level for level, token in efforts.items() if token in tokens}
    return levels.pop() if len(levels) == 1 else None


# --- runtime checks: what the CLI says it ran against what was asked --------------------------

PROOF_ERRORS = (
    subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error
)
_INVISIBLE = re.compile("[\u200b-\u200d\u2060\ufeff]")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _display_key(name: str) -> str:
    """A cursor model display name reduced to what init and --list-models agree on: invisible
    characters, the catalog marks `(current)`, `(default)` and `(current, default)`, the
    context-window token (256K, 1M) and runs of spaces are dropped. The rest must then be EQUAL:
    containment would pass a `High` run for a medium request."""
    name = _ANSI.sub("", _INVISIBLE.sub("", name))
    name = re.sub(r"\((?:current|default)(?:\s*,\s*(?:current|default))*\)", " ", name)
    name = re.sub(r"\b\d+[KM]\b", " ", name)
    return " ".join(name.split())


def cursor_catalog(child_env: dict[str, str], cwd: Path, wrap: list[str] = ()) -> dict[str, str]:
    """model id -> display name, from `cursor-agent --list-models`."""
    text = _stdout_of([*wrap, "cursor-agent", "--list-models"], launch_env(wrap, child_env, cwd), cwd)
    catalog = {}
    for line in text.splitlines():
        ident, sep, display = _ANSI.sub("", line).partition(" - ")
        if sep:
            catalog[ident.strip()] = display
    return catalog


def _norm_path_str(value: str | Path) -> str:
    try:
        return str(Path(value).resolve())
    except OSError:
        return os.path.normpath(str(value))


def _codex_read_only_policy(payload: dict) -> bool:
    has_perm = "permission_profile" in payload and payload["permission_profile"] is not None
    perm = payload.get("permission_profile")
    # Newer Codex CLI writes {"type": "disabled"} when permission_profile is inactive,
    # keeping the effective sandbox mode in sandbox_policy. Explicit empty {} fails closed.
    if isinstance(perm, dict) and perm.get("type") == "disabled":
        pol = payload.get("sandbox_policy")
    elif has_perm:
        pol = perm
    else:
        pol = payload.get("sandbox_policy")
    if isinstance(pol, str):
        return pol in ("read-only", "read_only")
    if not isinstance(pol, dict):
        return False
    net_ok = (
        pol.get("network") in (None, "restricted", "off", False)
        and pol.get("network_access") in (None, False)
    )
    # codex-cli >= 0.175 managed permission_profile: check file_system BEFORE mode/type shortcuts.
    if pol.get("type") == "managed" and isinstance(pol.get("file_system"), dict):
        fs = pol["file_system"]
        if fs.get("type") == "restricted":
            entries = fs.get("entries")
            if isinstance(entries, list) and entries and all(
                isinstance(e, dict) and e.get("access") == "read" for e in entries
            ):
                return net_ok
        return False
    if pol.get("type") in ("read-only", "read_only") or pol.get("mode") in ("read-only", "read_only"):
        return net_ok
    if pol.get("filesystem") in ("read-only", "read_only"):
        return net_ok
    return pol.get("root") == "read" and not pol.get("write") and net_ok


def codex_rollout_facts(home: Path, session: str | None, *, private: bool = False) -> dict:
    empty = {"found": False, "session_ids": [], "has_parent": False, "cwds": [],
             "turn_count": 0, "models": [], "efforts": [], "providers": [],
             "approval_policies": [], "read_only_policies": [], "model": None, "effort": None}
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9-]+", session):
        return empty
    files = list((home / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl"))
    if len(files) != 1:
        return empty
    session_ids: list[str] = []
    has_parent = False
    cwds: list[str] = []
    models: list[str | None] = []
    efforts: list[str | None] = []
    providers: list[str] = []
    approval_policies: list[str | None] = []
    read_only_policies: list[bool] = []
    turn_count = 0
    try:
        with contextlib.ExitStack() as stack:
            if private:
                if files[0].resolve() != files[0]:
                    return empty
                stream = read_regular_bytes(files[0], hw_scores.STDOUT_LIMIT_BYTES).decode("utf-8").split("\n")
            else:
                stream = stack.enter_context(files[0].open(encoding="utf-8"))
            for line in stream:
                if not line.strip():
                    continue
                event = json.loads(line)
                if not isinstance(event, dict):
                    continue
                etype = event.get("type")
                payload = event.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                if etype == "session_meta":
                    sid = payload.get("id")
                    if isinstance(sid, str) and sid and sid not in session_ids:
                        session_ids.append(sid)
                    source = payload.get("source")
                    if payload.get("parent") or payload.get("parent_id") or (
                            isinstance(source, dict) and source.get("subagent")):
                        has_parent = True
                    cwd_val = payload.get("cwd")
                    if isinstance(cwd_val, str) and cwd_val:
                        cwds.append(cwd_val)
                elif etype == "turn_context":
                    turn_count += 1
                    settings = (payload.get("collaboration_mode") or {}).get("settings") or {}
                    m = payload.get("model") or settings.get("model")
                    e = payload.get("effort") or settings.get("reasoning_effort")
                    models.append(m if isinstance(m, str) and m else None)
                    efforts.append(e if isinstance(e, str) and e else None)
                    prov = payload.get("model_provider") or payload.get("provider")
                    if isinstance(prov, str) and prov and prov not in providers:
                        providers.append(prov)
                    ap = payload.get("approval_policy")
                    approval_policies.append(ap if isinstance(ap, str) and ap else None)
                    read_only_policies.append(_codex_read_only_policy(payload))
                    cwd_val = payload.get("cwd")
                    if isinstance(cwd_val, str) and cwd_val:
                        cwds.append(cwd_val)
                    elif private:
                        return empty
    except (OSError, ValueError, TypeError, AttributeError, HwRunError):
        return empty
    uniq_models = {m for m in models if m is not None}
    uniq_efforts = {e for e in efforts if e is not None}
    single_model = next(iter(uniq_models)) if turn_count and len(uniq_models) == 1 and None not in models else None
    single_effort = next(iter(uniq_efforts)) if turn_count and len(uniq_efforts) == 1 and None not in efforts else None
    return {
        "found": True,
        "session_ids": session_ids,
        "has_parent": has_parent,
        "cwds": cwds,
        "turn_count": turn_count,
        "models": models,
        "efforts": efforts,
        "providers": providers,
        "approval_policies": approval_policies,
        "read_only_policies": read_only_policies,
        "model": single_model,
        "effort": single_effort,
    }


def _codex_rollout(home: Path, session: str | None) -> tuple[str | None, str | None]:
    facts = codex_rollout_facts(home, session)
    return facts["model"], facts["effort"]


CODEX_ROLLOUT_LINE_LIMIT = 1024 * 1024  # head первой строки rollout-файла: session_meta с инструкциями бывает ~30 КиБ
CODEX_TOKEN_PROBE = 256  # где в начале строки события искать "token_count" (живые rollouts: смещение 90)
CODEX_SESSION_DAY = 86400  # запас окна дней в обе стороны: часовой пояс папок сессий


def _codex_sessions_home(child_env: dict, wrap: list[str], job: Path, cwd: Path) -> Path:
    """Домашняя папка Codex, которой пользовался сам запуск (как у сверки модели): ревью под
    bwrap пишет сессии в верхний слой overlay своего .codex, правка — в CODEX_HOME/~/.codex."""
    if wrap:
        return job / "overlay" / "0" / "upper"
    # относительный CODEX_HOME Codex читает от папки задания, а не от папки раннера
    return Path(cwd) / (child_env.get("CODEX_HOME") or (Path.home() / ".codex"))


def _codex_rollout_link(path: Path) -> tuple[str | None, str | None]:
    """(своя сессия, родитель) по первой строке rollout-файла. Второй session_meta — копия
    родителя при fork: только первая строка идентифицирует сессию. Не JSON-объект, строка сверх
    предела — ValueError, отказ чтения — OSError: файл мог быть потомком, вызывающий ставит
    partial. Пустой файл (сессия только создаётся) и сессия без родителя — не потомок. Читается только начало файла:
    опознание не зависит от размера файла целиком — файл сверх предела чтения расхода
    опознаётся как потомок и даёт partial, а не теряется молча."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    dir_fd = os.open(path.parent, flags | os.O_DIRECTORY)
    try:
        fd = os.open(path.name, flags, dir_fd=dir_fd)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("rollout is not a regular file")
            head = b""
            while len(head) <= CODEX_ROLLOUT_LINE_LIMIT:
                chunk = os.read(fd, CODEX_ROLLOUT_LINE_LIMIT + 1 - len(head))
                if not chunk:
                    break
                head += chunk
                if b"\n" in chunk:
                    break  # хвост после первой строки не читается
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    first = head.partition(b"\n")[0]
    if not head:
        return None, None
    if len(first) > CODEX_ROLLOUT_LINE_LIMIT:
        raise ValueError("rollout head line is too long")
    try:
        event = json.loads(first)
    except RecursionError as exc:
        raise ValueError("rollout head is not readable") from exc
    payload = event.get("payload") if isinstance(event, dict) else None
    if not isinstance(event, dict) or event.get("type") != "session_meta" or not isinstance(payload, dict):
        raise ValueError("rollout head is not session_meta")
    source = payload.get("source")
    spawn = (source.get("subagent") or {}).get("thread_spawn") \
        if isinstance(source, dict) and isinstance(source.get("subagent"), dict) else None
    parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
    parent = parent if isinstance(parent, str) and parent else payload.get("parent_thread_id")
    own = payload.get("id")
    own = own if isinstance(own, str) and own else None
    parent = parent if isinstance(parent, str) and parent else None
    return own, parent


def _codex_rollout_tokens(path: Path) -> tuple[tuple | None, bool]:
    """(расход rollout-файла, битые ли данные). Расход — последнее событие token_count с
    payload.info.total_token_usage (накопительный счётчик сессии, у fork-сессий с нуля),
    нормализуется той же codex_usage. Файл читается построчно в пределах общего предела файла:
    JSON разбирается только у строк-кандидатов ("token_count" в начале строки), длинные строки
    текста инструмента — обычное дело — не разбираются и измерение не портят. info: null или
    без info — обычные события Codex (лимиты), не битые. Битая строка-кандидат, счётчик,
    объявленный не объектом, недоступный или недочитанный файл — флаг True: измеренное
    сохраняется, попытка помечается неполной."""
    import hw_work_stats

    usage = None
    broken = False
    try:
        handle, size = hw_scores._read_small(path, hw_scores.STDOUT_LIMIT_BYTES)
    except (OSError, ValueError):  # симлинк, не файл, больше предела чтения
        return None, True
    with handle:
        remaining = size
        while remaining:
            try:
                raw = handle.readline(remaining)
            except OSError:  # измеренное до сбоя сохраняется, остаток помечен ниже
                break
            if not raw:
                break
            remaining -= len(raw)
            if b'"token_count"' not in raw[:CODEX_TOKEN_PROBE]:
                continue  # не событие расхода: содержимое строки не разбирается, любой длины
            try:
                event = json.loads(raw)
            except (ValueError, RecursionError):
                broken = True
                continue
            payload = event.get("payload") if isinstance(event, dict) else None
            if not (isinstance(payload, dict) and payload.get("type") == "token_count"):
                continue
            info = payload.get("info")
            if not isinstance(info, dict):
                continue  # info: null или без info — обычные события Codex (лимиты), не битые
            counter = info.get("total_token_usage")
            if not isinstance(counter, dict):
                if "total_token_usage" in info:
                    broken = True  # счётчик объявлен, но не объект: измерения нет, попытка неполная
                continue
            try:
                usage = hw_work_stats.codex_usage(counter)
            except ValueError:  # негодный счётчик не затирает последнее годное измерение
                broken = True
        if remaining:
            broken = True
    return usage, broken


def _codex_child_usage(receipt: dict | None, home: Path, session: str | None, start: float, end: float) -> dict | None:
    """Квитанция native_usage корня с прибавленным расходом дочерних сессий Codex.
    Потомки — в <home>/sessions/ГГГГ/ММ/ДД/rollout-*.jsonl: связь по первой строке session_meta
    (payload.id — своя сессия, parent из payload.source.subagent.thread_spawn.parent_thread_id
    или payload.parent_thread_id), замыкание от сессии корня. Папки дней — от старта задания
    до конца с запасом суток в обе стороны; целиком читаются только файлы потомков. Сбой учёта
    не трогает результат задания: ошибка чтения потомка или папки — partial, измеренное
    сохраняется; нет папки сессий или ничего не найдено — квитанция корня как есть. В квитанции
    только числа: totals — вся сумма, partial, необязательное child_sessions — число потомков.
    receipt None: корень сорвался (отказ хода, таймаут) и в stdout расхода нет — его расход
    берётся из собственного rollout-файла, если он есть, и попытка всегда partial."""
    import hw_work_stats

    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9-]+", session):
        return receipt
    lost_root = receipt is None
    base = receipt if receipt is not None else {
        "version": hw_work_stats.USAGE_VERSION, "totals": {}, "partial": True}
    totals = base["totals"]
    partial = bool(base.get("partial"))
    files: dict[str, Path] = {}
    children: dict[str, list[str]] = {}
    sessions = home / "sessions"
    scan: Path | None = None
    try:
        info = sessions.stat()
    except FileNotFoundError:
        pass  # нет папки сессий: ничего не найдено, квитанция корня как есть
    except OSError:
        partial = True  # папка есть, но не читается: корень сохраняется, попытка неполная
    else:
        scan = sessions if stat.S_ISDIR(info.st_mode) else None
    if scan is not None:
        day = date.fromtimestamp(max(0.0, min(start, end)) - CODEX_SESSION_DAY)
        last = date.fromtimestamp(max(0.0, max(start, end)) + CODEX_SESSION_DAY)
        while day <= last:
            folder = scan / f"{day:%Y/%m/%d}"
            try:
                with os.scandir(folder) as entries:
                    names = [entry.name for entry in entries
                             if entry.name.startswith("rollout-") and entry.name.endswith(".jsonl")
                             and entry.is_file(follow_symlinks=False)]
            except FileNotFoundError:
                day += timedelta(days=1)
                continue
            except OSError:  # день есть, но не читается: потомков в нём не видно
                partial = True
                day += timedelta(days=1)
                continue
            for name in names:
                try:
                    own, parent = _codex_rollout_link(folder / name)
                except (OSError, ValueError):  # не опознан: мог быть потомком
                    partial = True
                    continue
                if own == session:
                    files[own] = folder / name
                elif own is not None and parent is not None:
                    files[own] = folder / name
                    children.setdefault(parent, []).append(own)
            day += timedelta(days=1)
    seen = {session}
    stack = [session]
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in seen:  # потомки потомков — тем же замыканием
                seen.add(child)
                stack.append(child)
    found = seen - {session}
    if not found and not partial and not lost_root:
        return receipt  # ничего не найдено и всё читалось: квитанция корня как есть
    if not found and not lost_root:
        # папка/день не читались: корень сохраняется, попытка неполная, потомков не видно
        return {"version": base.get("version"),
                "totals": {field: totals.get(field) or 0 for field in hw_work_stats.FIELDS},
                "partial": True}
    sums = Counter({field: totals.get(field) or 0 for field in hw_work_stats.FIELDS})
    for own in sorted(found | ({session} & files.keys() if lost_root else set())):
        values, broken = _codex_rollout_tokens(files[own])
        partial = partial or broken
        if values is None or values[5] > hw_scores.MAX_TOKENS:  # без читаемого/представимого расхода
            partial = True
            continue
        sums.update(dict(zip(hw_work_stats.FIELDS, values)))
    if any(value > hw_scores.MAX_TOKENS for value in sums.values()):
        return None  # сумма сверх предела формата не записывается как измерение
    if not sums["total"]:
        return None  # ни корень, ни потомки не измерены
    return {"version": base.get("version"), "totals": {field: sums[field] for field in hw_work_stats.FIELDS},
            "partial": partial, **({"child_sessions": len(found)} if found else {})}


def _runtime_vendor_families(models: list[str], *, matched_fallback: str | None = None) -> list[str]:
    try:
        reg = model_registry()
        index = reg.vendor_families_by_model()
    except (model_registry().RegistryError, OSError, TypeError, ValueError):
        return []
    found: set[str] = set()
    for mid in models:
        found.update(reg.vendor_of_model(mid, index))
    if not found and matched_fallback:
        found.update(reg.vendor_of_model(matched_fallback, index))
    return sorted(found)


def _job_journal_hashes(job: Path) -> dict[str, str]:
    import hashlib

    hashes: dict[str, str] = {}
    for name in ("request.json", "command.json", "stdout.txt", "stderr.txt", "final.txt", "result.json"):
        path = job / name
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                st = os.fstat(stream.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    continue
                digest = hashlib.sha256()
                for chunk in iter(lambda: stream.read(65536), b""):
                    digest.update(chunk)
            hashes[name] = digest.hexdigest()
        except OSError:
            continue
    return hashes


def confined_review_facts(result: dict | None = None, *, job_dir: Path | str | None = None) -> dict:
    """Normalized authenticated facts from a confined review run for downstream consumers."""
    job = Path(job_dir) if job_dir is not None else (
        Path(result["job_dir"]) if isinstance(result, dict) and result.get("job_dir") else None
    )
    if result is None:
        if job is None:
            raise HwRunError("confined_review_facts needs result or job_dir")
        result = read_json(job / "result.json")
    proof = result.get("runtime_proof") if isinstance(result.get("runtime_proof"), dict) else {}
    exact = "review_admission" in result
    observed_models = list(proof.get("observed_models") or [])
    if not exact and not observed_models and isinstance(proof.get("observed_model"), str) and proof["observed_model"]:
        observed_models = [proof["observed_model"]]
    observed_providers = list(proof.get("observed_providers") or [])
    vendors = list(proof.get("vendor_families") or [])
    if exact:
        vendors = _runtime_vendor_families(observed_models)
    elif not vendors and observed_models:
        fallback = result.get("resolved_model_id") if proof.get("model_match") is True else None
        vendors = _runtime_vendor_families(observed_models, matched_fallback=fallback)
    confinement = result.get("confinement")
    confined = confinement == "bwrap_read_only"
    model_verified = (
        result.get("status") == "ok"
        and proof.get("model_match") is True
        and (len(observed_models) == 1 or bool(result.get("model_switches")))
    )
    cli_proof_ro = proof.get("read_only_verified")
    read_only_verified = bool(
        confined
        and model_verified
        and not proof.get("error")
        and (cli_proof_ro is True or (cli_proof_ro is None and not result.get("denied_actions")))
    )
    if exact or result.get("cli") == "codex" or "permission_profile" in proof or cli_proof_ro is False:
        read_only_verified = bool(confined and model_verified and cli_proof_ro is True
                                  and not proof.get("error") and not result.get("denied_actions"))
    hashes = _job_journal_hashes(job) if job is not None and job.is_dir() else dict(result.get("journal_hashes") or {})
    return {
        "task_mode": result.get("mode"),
        "confinement": confinement,
        "confined": confined,
        "read_only_verified": read_only_verified,
        "model_verified": model_verified,
        "observed_model": proof.get("observed_model") or (observed_models[0] if len(observed_models) == 1 else None),
        "observed_models": observed_models,
        "observed_providers": observed_providers,
        "vendor_families": vendors,
        "journal_hashes": hashes,
        **({"native_review": proof.get("native_review"), "review_admission": result["review_admission"]} if exact else {}),
    }


# Доказательство по сохранившемуся stdout читает файлы крупнее обычного образца
# (STDOUT_LIMIT_BYTES): большой журнал — не повод терять доказательство автора (#978).
PROOF_STDOUT_LIMIT_BYTES = 256 * 1024 * 1024


def retained_execution_proof(exe: str, job: Path) -> dict:
    """Доказательство модели для задания, кончившего failed/cancelled (#978): наблюдённые модели —
    только из собственного сохранившегося stdout задания, тем же парсером и в тех же строгих
    формах, что у разбора живого запуска (план и запрос доказательством не служат вовсе).
    Строки длиннее 1 МБ пропускаются, файл крупнее PROOF_STDOUT_LIMIT_BYTES не читается.
    Ничего не наблюдено (агент не стартовал, журнал пуст или чрезмерен, разбор не удался) —
    пустой dict: authors() тогда отказывает — fail closed."""
    events: list[dict] = []
    try:
        handle, size = hw_scores._read_small(Path(job) / "stdout.txt", PROOF_STDOUT_LIMIT_BYTES)
        with handle:
            remaining, oversized = size, False
            while remaining:
                raw = handle.readline(min(remaining, 1024 * 1024 + 1))
                if not raw:
                    break
                remaining -= len(raw)
                if oversized or len(raw) > 1024 * 1024:
                    oversized = not raw.endswith(b"\n")
                    continue
                try:
                    event = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(event, dict):
                    events.append(event)
    except (OSError, ValueError):
        return {}
    try:
        parsed = PARSERS[exe](events, "")
    except PROOF_ERRORS:
        return {}
    models = [m for m in (parsed.get("observed_models") or []) if isinstance(m, str) and m]
    if not models and isinstance(parsed.get("reported_model"), str) and parsed["reported_model"]:
        models = [parsed["reported_model"]]
    if not models:
        return {}
    return {
        "observed_models": models,
        "observed_providers": [p for p in (parsed.get("observed_providers") or [])
                               if isinstance(p, str) and p],
        "observed_model": models[0] if len(models) == 1 else None,
        "vendor_families": _runtime_vendor_families(models),
        "proof_source": "retained_stdout",
    }


def verify_runtime(
    plan: dict, verdict: dict, child_env: dict[str, str], cwd: Path, wrap: list[str] = (), layer: Path | None = None,
    *, probe_home: Path | None = None,
) -> tuple[dict, dict]:
    """A successful run is compared with the request. A level or model the CLI did not confirm
    fails the job (the output stays in the receipt); None never counts as a match. A proof that
    cannot be read or has an unexpected shape is a terminal `model_unverified`, never a crash."""
    proofs: dict = {}
    try:
        return _verify_runtime(plan, verdict, child_env, cwd, proofs, wrap, layer, probe_home=probe_home)
    except PROOF_ERRORS as exc:
        proofs["error"] = type(exc).__name__
        return {**verdict, "status": "failed", "reason": "model_unverified"}, proofs


def _verify_runtime(
    plan: dict, verdict: dict, child_env: dict[str, str], cwd: Path, proofs: dict, wrap: list[str] = (),
    layer: Path | None = None, *, probe_home: Path | None = None,
) -> tuple[dict, dict]:
    exe, effort, token = plan["cli"], plan["requested_effort"], plan["native_effort_token"]
    is_review = plan.get("task_mode") == "review" or probe_home is not None
    exact_review = is_review and (plan.get("exact_review") or probe_home is not None)
    switched = bool(plan.get("switched"))

    def finalize_proofs(matched_fallback: str | None = None) -> None:
        obs_models = list(proofs.get("observed_models") or [])
        if not obs_models and isinstance(proofs.get("observed_model"), str) and proofs["observed_model"]:
            obs_models = [proofs["observed_model"]]
        proofs["observed_models"] = obs_models
        proofs.setdefault("observed_providers", [])
        proofs["vendor_families"] = _runtime_vendor_families(obs_models, matched_fallback=matched_fallback)

    def fail(reason: str) -> tuple[dict, dict]:
        finalize_proofs()
        return {**verdict, "status": "failed", "reason": reason}, proofs

    if exe in ("pi", "codex", "claude"):
        rollout_model = rollout_effort = False
        facts = None
        if exe == "codex":
            codex_home = Path(child_env.get("CODEX_HOME") or (Path.home() / ".codex"))
            if probe_home is not None:
                facts = codex_rollout_facts(probe_home / ".codex", verdict.get("session_id"), private=True)
                if not facts["found"] or facts["session_ids"] != [verdict.get("session_id")]:
                    return fail("model_unverified")
                if facts["model"] != plan["resolved_model_id"]:
                    return fail("model_mismatch" if facts["model"] else "model_unverified")
                if effort is not None and facts["effort"] != token:
                    return fail("effort_mismatch" if facts["effort"] else "effort_unverified")
            else:
                if wrap and layer is not None:
                    codex_home = layer / "0" / "upper"
                facts = codex_rollout_facts(codex_home, verdict.get("session_id"))
            proofs["observed_providers"] = list(facts["providers"])
            seen_models = sorted({m for m in facts["models"] if isinstance(m, str) and m})
            proofs["observed_models"] = seen_models
            rollout_model = not verdict.get("reported_model")
            rollout_effort = not verdict.get("reported_thinking")
            verdict = {**verdict, "reported_model": verdict.get("reported_model") or facts["model"],
                       "reported_thinking": verdict.get("reported_thinking") or facts["effort"]}
        else:
            obs_models = [m for m in (verdict.get("observed_models") or []) if isinstance(m, str) and m]
            if not obs_models and isinstance(verdict.get("reported_model"), str) and verdict["reported_model"]:
                obs_models = [verdict["reported_model"]]
            proofs["observed_models"] = obs_models
            proofs["observed_providers"] = [
                p for p in (verdict.get("observed_providers") or []) if isinstance(p, str) and p
            ]
        reported = verdict.get("reported_model")
        proofs["observed_model"] = reported if isinstance(reported, str) else None
        if exe != "codex" and len(proofs["observed_models"]) > 1 and not switched:
            proofs["model_match"] = False
            return fail("model_mismatch")
        if exe == "pi" and probe_home is not None and proofs["observed_providers"] != [plan.get("provider")]:
            return fail("model_unverified")
        if facts and facts["found"]:
            if len({m for m in facts["models"] if m is not None}) > 1 and not switched:
                proofs["model_match"] = False
                return fail("model_mismatch")
            if (facts["has_parent"]
                    or (facts["session_ids"] and verdict.get("session_id") not in facts["session_ids"])
                    or facts["turn_count"] == 0
                    or any(m is None for m in facts["models"])):
                proofs["model_match"] = False
                return fail("model_mismatch" if proofs["observed_model"] and not rollout_model else "model_unverified")
        proofs["model_match"] = isinstance(reported, str) and reported == plan["resolved_model_id"]
        if not proofs["model_match"]:
            return fail("model_mismatch" if proofs["observed_model"] and not rollout_model else "model_unverified")
        observed = verdict.get("reported_thinking")
        proofs["observed_effort"] = observed
        proofs["effort_match"] = None if effort is None else observed == token
        if effort is not None and observed != token:
            return fail("effort_mismatch" if observed is not None and not rollout_effort else "effort_unverified")
        if exe == "codex" and is_review:
            expected_cwd = _norm_path_str(cwd)
            cwds_ok = bool(facts and facts["cwds"]) and all(_norm_path_str(c) == expected_cwd for c in facts["cwds"])
            policies_ok = bool(facts and facts["turn_count"]) and all(
                p == "never" for p in facts["approval_policies"]
            ) and all(facts["read_only_policies"])
            proofs["read_only_verified"] = bool(facts and facts["found"] and not facts["has_parent"] and cwds_ok and policies_ok)
            if not proofs["read_only_verified"]:
                return fail("read_only_unverified")
    elif exe == "opencode2":
        session = verdict.get("session_id")
        try:
            # Read the same isolated store, before its overlay is dropped.
            if is_review and (not isinstance(session, str) or not session):
                return fail("model_unverified")
            if exact_review and not re.fullmatch(r"ses_[A-Za-z0-9_-]+", session):
                return fail("model_unverified")
            standalone = ["--standalone"] if wrap else []
            export = _export([exe, "session", "export", *standalone, session], child_env, cwd, wrap,
                             strict=is_review)
            seen = _opencode_native_review(export, session) if is_review else _opencode_proof(export, session)
        except PROOF_ERRORS as exc:
            proofs["error"] = type(exc).__name__
            message = str(exc).strip()
            if message:
                proofs["error_message"] = message[:200]
            return fail("model_unverified")
        obs_models = [m for m in (seen.get("observed_models") or []) if isinstance(m, str) and m]
        if not obs_models and seen.get("model"):
            obs_models = [seen["model"]]
        proofs.update(
            observed_model=seen["model"],
            observed_models=obs_models,
            observed_providers=seen.get("observed_providers") or [],
            observed_effort=seen["variant"],
            agent=seen["agent"],
        )
        if len(obs_models) > 1 and not switched:
            proofs["model_match"] = False
            return fail("model_mismatch")
        proofs["model_match"] = seen["model"] == plan["resolved_model_id"]
        if not proofs["model_match"]:
            return fail("model_mismatch" if seen["model"] else "model_unverified")
        if effort is not None and seen["variant"] != token:
            return fail("effort_mismatch" if seen["variant"] else "effort_unverified")
        if exact_review:
            proofs["native_review"] = {"source": "opencode_session_export", "session_id": session,
                                       "models": seen["generations"]}
    elif exe == "cursor-agent":
        reported = verdict.get("reported_model")
        proofs["observed_model"] = reported if isinstance(reported, str) else None
        proofs["observed_models"] = [reported] if isinstance(reported, str) and reported else []
        if not isinstance(reported, str):
            return fail("model_unverified")
        catalog = cursor_catalog(child_env, cwd, wrap)
        expected = catalog.get(plan["resolved_model_id"])
        proofs["expected_model"] = expected
        if expected is None or not reported:
            return fail("model_unverified")
        proofs["model_match"] = _display_key(expected) == _display_key(reported)
        same = {i for i, d in catalog.items() if _display_key(d) == _display_key(reported)}
        if exact_review and proofs["model_match"]:
            if same != {plan["resolved_model_id"]}:
                return fail("model_unverified")
            proofs.update(observed_model=plan["resolved_model_id"], observed_models=sorted(same))
        if effort is not None:  # the level is part of the model id: name it from init + catalog
            proofs["observed_effort"] = _observed_level(same, plan["efforts"])
        if not proofs["model_match"]:
            return fail("model_mismatch")
        if effort is not None and proofs["observed_effort"] is None:
            return fail("effort_unverified")
    elif exe == "agy":
        # `--output-format json` carries no model field; agy's own conversation metadata does, and
        # the level is part of the model id. The generating model is decoded from the
        # gen_metadata protobuf (field 3 -> subfield 28): model-like strings elsewhere in the
        # row (prompt text, tool catalogs, helper-model lists) are never evidence, and the
        # requested model is never trusted.
        candidates = {plan["resolved_model_id"], *plan["efforts"].values()}
        session = verdict.get("session_id")
        if exact_review:
            rows = _agy_model_rows(session, layer, overlay_only=True, probe_home=probe_home)
            if not wrap or not rows or any(len(row) != 1 for row in rows):
                return fail("model_unverified")
            found = set().union(*rows)
            if len(found) != 1:
                return fail("model_mismatch")
        else:
            found = _agy_models_found(session, layer)
        proofs["expected_model"] = plan["resolved_model_id"]
        proofs["observed_models"] = sorted(found)
        proofs["observed_model"] = next(iter(found)) if len(found) == 1 else None
        proofs["model_match"] = found == {plan["resolved_model_id"]}
        if not found:
            return fail("model_unverified")
        if found - candidates:
            return fail("model_mismatch")
        proofs["observed_effort"] = _observed_level(found, plan["efforts"]) if effort is not None else None
        if effort is not None:
            if proofs["observed_effort"] is None:
                return fail("effort_unverified")
            if proofs["observed_effort"] != effort:
                return fail("effort_mismatch")
        elif not proofs["model_match"]:
            return fail("model_mismatch")
        if exact_review and proofs["model_match"]:
            proofs["native_review"] = {"source": "agy_conversation", "session_id": session,
                                       "models": [next(iter(row)) for row in rows]}
    elif exe == "hermes":
        # Единственное доказательство — state.db: модель главного цикла, которую Hermes послал в API.
        # Это запись самой программы, не ответ сервера. Уровень усилия база не хранит.
        reported = verdict.get("reported_model")
        proofs["observed_model"] = reported if isinstance(reported, str) else None
        proofs["observed_models"] = [reported] if isinstance(reported, str) and reported else []
        if not isinstance(reported, str) or not reported:
            return fail("model_unverified")
        proofs["model_match"] = reported == plan["resolved_model_id"]
        if not proofs["model_match"]:
            return fail("model_mismatch")
    if is_review and exe != "codex":
        proofs["read_only_verified"] = bool(wrap)
    finalize_proofs(matched_fallback=plan["resolved_model_id"] if proofs.get("model_match") else None)
    return verdict, proofs


def _launch_failed(
    job: Path, *, job_id: str, agent_id: str, effort: str | None, started: float, exc: BaseException,
    task_id: str | None, owner: str | None,
    school: str = DEFAULT_SCHOOL, work_kind: str | None = None, kit: str = DEFAULT_KIT,
    kit_reason: str | None = None, auto_continues: int = 0, selection: dict | None = None,
    slot_waited: float = 0.0,
) -> dict:
    # Бронь hermes здесь не возвращается: сбой мог случиться и после старта. Её вернул тот, кто видел,
    # что процесс не создан; оборванные после Popen закрыл _hermes_abort, остальные спишет следующий запуск.
    elapsed = round(max(0.0, time.time() - started - slot_waited), 2)
    # Сообщение HwRunError уже печатает stdout отказа; квитанция задания хранит ту же причину,
    # прошедшую общую чистку секретов и обрезанную до последних 300 знаков. Для прочих
    # исключений — только имя типа и errno: сообщение OSError несёт пути и значения аргументов.
    if isinstance(exc, HwRunError):
        stderr_tail = hw_events.scrub_secrets(str(exc))[-300:]
    else:
        stderr_tail = f"{type(exc).__name__} {errno.errorcode.get(getattr(exc, 'errno', None) or 0, 'ERR')}"
    result = {
        "job_id": job_id,
        "job_dir": None,
        "task_id": task_id,
        "owner": owner,
        "agent": agent_id,
        "effort": effort,
        "school": school, "preset": school,  # отказ запуска не теряет школу: list показывает её (review 6b368d8)
        "kit": kit,  # и комплект: отказ запуска bare-задания не читается как full
        "kit_reason": kit_reason,
        "work_kind": work_kind,  # и вид работы: заявленный --kind читается и в квитанции отказа
        "rc": None,
        "elapsed_s": elapsed,
        "answer": "",
        "status": "failed",
        "reason": "launch_error",
        "stderr_tail": stderr_tail,
        **({"auto_continues": auto_continues} if auto_continues else {}),  # счёт прежних попыток
        **({"selection": selection} if isinstance(selection, dict) else {}),
    }
    # The job folder may be the very thing that cannot be written: the caller still gets the JSON.
    with contextlib.suppress(OSError):
        private_directory(jobs_root())
        private_directory(job)
        result["job_dir"] = str(job)  # only a folder that exists is reported
        cancelled = _launch_cancelled(job)
        if cancelled:
            result.update(reason="cancelled", stderr_tail="")
        result = write_result(job, result)
        if cancelled:
            append_job_event(job, result)
            return result
        _write_job_status(
            job,
            {
                "state": "failed",
                "reason": "launch_error",
                "task_id": task_id,
                "owner": owner,
                "school": school, "preset": school,
                "kit": kit,
                "kit_reason": kit_reason,
                "started_at": started,
                "finished_at": time.time(),
                "duration_s": elapsed,
            },
            result.get("selection"),
        )
    append_job_event(job, result)  # журнал не ломает и отказ запуска
    return result


def _abandoned_new_job(job: Path, exc: BaseException, *, new_job: bool, job_id: str, agent_id: str,
                       effort: str | None, started: float, task_id: str | None, owner: str | None,
                       school: str, work_kind: str | None = None, kit: str = DEFAULT_KIT,
                       kit_reason: str | None = None, selection: dict | None = None,
                       slot_waited: float = 0.0) -> None:
    """Сбой нового старта после создания каталога задания не оставляет его без status.json
    (дефект 11.11): пишется пара статус+квитанция с причиной — тот же путь, что у
    OSError-сбоя запуска; сам отказ (rc) сохраняется у вызывающего. Повтор (каталог
    существовал раньше) не трогается: у него статус был до нас."""
    if not new_job or not job.is_dir():
        return
    with contextlib.suppress(OSError), job_lock(job):
        status_path = job / "status.json"
        if status_path.exists():
            with contextlib.suppress(OSError, ValueError):
                if read_json(status_path).get("state") not in ("starting", "cancelled"):
                    return
        _launch_failed(job, job_id=job_id, agent_id=agent_id, effort=effort, started=started,
                       exc=exc, task_id=task_id, owner=owner, school=school, work_kind=work_kind,
                       kit=kit, kit_reason=kit_reason, selection=selection, slot_waited=slot_waited)


def job_status(job: Path) -> dict:
    """Статус задания; школа выправляется _with_school (у старых заданий поля school нет)."""
    return _with_school(_job_status(job))


def _job_status(job: Path, *, already_locked: bool = False) -> dict:
    with (contextlib.nullcontext() if already_locked else job_lock(job)):
        status = read_json(job / "status.json")
        if status.get("state") == "lost":
            # A crash between the two writes below leaves lost without a result: finish it here,
            # idempotently (review 25.10).
            _recovered_result(job, status)
        if status.get("state") == "starting":
            if _runner_alive(status):
                # Подготовка идёт, раннер жив. Читателям статуса (list, занятость, cancel,
                # wait) состояние показывается как running с пометкой preparing: «starting» —
                # внутренняя метка файла, по которой плагин привязывает задание по runner_pid
                # ещё до запуска агента, а восстановление отличает мёртвый раннер (lost).
                return {**status, "state": "running", "preparing": True}
            # PID мог остаться неопубликованным после Popen: папку нельзя считать свободной.
            if status.get("pid"):
                kill_group(int(status["pid"]), expect_start=status.get("pid_start"))
            status = {**status, "state": "lost", "reason": "runner_gone", "survivors_unverified": True}
            status.update(_receipt_selection(job, status))
            _write_job_status(job, status, status.get("selection"))
            append_job_event(job, _recovered_result(job, status))
            return status
        if status.get("state") != "running":
            return status
        if _runner_alive(status):
            # The runner owns a live job: it watches the agent's progress and writes the result. Its
            # agent may already have exited while the result is being finalised; that is not a
            # lost job (found by the HWR-A05 cancel-race test).
            return status
        pid, pid_start = int(status.get("pid") or 0), status.get("pid_start")
        if (job / "result.json").exists():
            # The runner wrote its result and died before status.json: the result decides, so
            # status, result and exit code still agree (mirror of the lost-without-result case).
            verified = kill_group(pid, expect_start=pid_start)
            if not verified:
                status["survivors_unverified"] = True
            result = read_json(job / "result.json")
            # частичная работа сохраняет свой статус: partial не превращается в failed
            state = {"ok": "done", "partial": "partial"}.get(result.get("status"), "failed")
            state = "cancelled" if result.get("reason") == "cancelled" else state
            status = {**status, "state": state, "reason": result.get("reason")}
            _write_job_status(job, status)
            return status
        if not pid_alive(pid):
            # The recorded start time fences surviving members when the leader is gone.
            verified = kill_group(pid, expect_start=pid_start)
            status = {**status, "state": "lost", "reason": "process_gone"}
            if not verified:
                status["survivors_unverified"] = True
        elif "runner_pid" in status:
            # Nobody watches the job any more: stop the orphan instead of leaving it running.
            verified = kill_group(pid, expect_start=pid_start)
            status = {**status, "state": "lost", "reason": "runner_gone"}
            if not verified:
                status["survivors_unverified"] = True
        else:
            return status
        status.update(_receipt_selection(job, status))
        _write_job_status(job, status, status.get("selection"))
        append_job_event(job, _recovered_result(job, status))
    return status


def _runner_alive(status: dict) -> bool:
    """The runner that wrote this status still runs: same pid and, when recorded, same start
    time, so a pid reused after the runner died does not keep the job "running" forever."""
    runner = status.get("runner_pid")
    return process_alive(int(runner), status.get("runner_start"), alive=pid_alive, ticks=start_ticks) if runner is not None else False


def _stderr_tail(stderr: Path) -> str:
    try:
        return hw_events.scrub_secrets(read_job_text(stderr, errors="replace").strip())[-300:]
    except OSError:
        return ""


def _recovered_result(job: Path, status: dict) -> dict:
    """A job whose runner can no longer write its result gets a terminal failed one, written
    once, so `result` is as final as `status` (audit HWR-A03). task_id and owner ride along
    from the status, so a recovered result answers "whose task was this" too. Called under
    the job lock."""
    path = job / "result.json"
    if path.exists():
        return read_json(path)
    stderr = job / "stderr.txt"
    school = _accepted_school(status.get("school") or status.get("preset"))
    kit = status.get("kit") if isinstance(status.get("kit"), str) and status.get("kit") else None
    kit_reason = status.get("kit_reason") if isinstance(status.get("kit_reason"), str) and status.get("kit_reason") else None
    result = {
        "job_id": job.name,
        "job_dir": str(job),
        "status": "failed",
        "reason": status.get("reason") or status.get("state"),
        "rc": None,
        "answer": "",
        # школа статуса, если там она есть; нет — доедет из request.json (write_result, ревью #665)
        **({"school": school, "preset": school} if school else {}),
        # комплект — из статуса, если там он есть; нет — доедет из request.json (write_result)
        **({"kit": kit} if kit else {}),
        **({"kit_reason": kit_reason} if kit_reason else {}),
        "recovered": True,  # written by status/result after the runner was gone
        "stderr_tail": _stderr_tail(stderr),
    }
    for key in ("task_id", "owner"):  # только у заданий с задачей/владельцем
        if status.get(key):
            result[key] = status[key]
    return write_result(job, result)  # вид работы и школа — из request.json, как у любого итога


def _recollect_proof(job: Path) -> dict:
    """Разовый аудируемый пересбор доказательства автора у уже закончившегося failed-задания
    (#978): тот же сборщик, что у раннера, по собственному сохранившемуся stdout задания;
    из запроса и плана модель не берётся. Наблюдённые модели в квитанции уже есть — отказ
    (перезапись честного доказательства не нужна); ничего не наблюдено — отказ: пустое
    доказательство честнее пересобранного из чего попало."""
    with job_lock(job):
        if not (job / "result.json").is_file():
            raise HwRunError("recollect-proof: у задания нет result.json — пересобирать нечего")
        result = read_json(job / "result.json")
        status = read_json(job / "status.json") if (job / "status.json").is_file() else {}
        if result.get("status") != "failed" or status.get("state") == "running":
            raise HwRunError("recollect-proof: задание не в терминальном failed — отказ")
        proof = result.get("runtime_proof") if isinstance(result.get("runtime_proof"), dict) else {}
        observed = [m for m in (proof.get("observed_models") or []) if isinstance(m, str) and m]
        if observed or (isinstance(proof.get("observed_model"), str) and proof["observed_model"]) \
                or proof.get("native_review"):
            raise HwRunError("recollect-proof: доказательство автора в квитанции уже есть — отказ")
        try:
            argv = read_json(job / "command.json").get("argv")
        except (OSError, ValueError):
            argv = None
        exe = argv[0] if isinstance(argv, list) and argv and isinstance(argv[0], str) else None
        if exe not in PARSERS:
            raise HwRunError("recollect-proof: программу задания из command.json не определить — отказ")
        proof = retained_execution_proof(exe, job)
        if not proof:
            raise HwRunError("recollect-proof: в сохранившемся stdout задания нет наблюдений модели — отказ")
        proof["recollected"] = True  # аудит: доказательство пересобрано после окончания задания
        # Итоговое событие задания уже записал раннер: второе посчитало бы задание дважды (#982)
        return write_result(job, {**result, "runtime_proof": proof})


def job_result(job: Path, *, recollect_proof: bool = False) -> dict:
    if recollect_proof:
        return _recollect_proof(job)
    if (job / "result.json").exists():
        return _with_school(read_json(job / "result.json"))  # preset→school, нет обоих — ub
    status = job_status(job)  # writes the recovered result if the job turned out lost
    with job_lock(job):
        if (job / "result.json").exists():
            return _with_school(read_json(job / "result.json"))
        if status.get("state") == "cancelled" and not _runner_alive(status):
            return _recovered_result(job, {**status, "reason": "cancelled"})  # school, task_id, owner — из статуса
    return {"job_id": job.name, "status": status.get("state"), "reason": status.get("reason"),
            **_school_fields(status)}  # результата ещё нет — школа та же, что у статуса


def state_dir() -> Path:
    """${XDG_STATE_HOME:-~/.local/state}/hw-run — общий корень состояния; env читается
    в момент вызова, как в hw_scores/hw_events, чтобы тесты подменяли каталог."""
    base = os.environ.get("XDG_STATE_HOME") or Path(os.environ.get("HOME") or Path.home()) / ".local" / "state"
    return Path(base) / "hw-run"


def owned_unwritable_directory(path: Path) -> None:
    """Каталог для общего замка: создаётся приватным, если его нет; существующий — свой
    настоящий каталог (не симлинк), куда не пишут группа и прочие. 0755 годится (его
    создаёт и прочий код при umask 022): читать его другим можно, подменить содержимое
    нельзя. Открытый на запись или чужой — отказ без chmod (решение #445)."""
    if not path.exists() and not path.is_symlink():
        private_directory(path)
        return
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise PermissionError(errno.EACCES, "state directory is not owned or is writable by others") from exc
        raise
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise PermissionError(errno.EACCES, "state directory is not owned or is writable by others")


@contextlib.contextmanager
def tasks_lock(wait_s: float | None = None, *, deadline: float | None = None, check_interrupt=None):
    """Общий замок задач: flock на <состояние>/tasks.lock (O_NOFOLLOW, 0600 — тот же приём,
    что _busy_lock плагина hw-run). Ожидание ограничено (wait_s перекрывает TASKS_LOCK_WAIT_S,
    0 — одна неблокирующая попытка), затем понятный отказ; зависший держатель не блокирует
    навсегда — close снимает flock.

    Путь не меняется между выпусками: старый и новый hw-run при выкатке берут один и тот
    же замок. Каталог состояния должен быть своим и закрытым на запись для группы и прочих
    (owned_unwritable_directory): иначе посторонний мог бы переименовать замок, пока он
    занят, и второй запуск прошёл бы одновременно. Приватности (0700) от него не требуем —
    его создаёт и прочий код обычным mkdir."""
    owned_unwritable_directory(state_dir())
    fd = os.open(state_dir() / "tasks.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise HwRunError("небезопасный файл замка задач")
        if info.st_mode & 0o777 != 0o600:
            os.fchmod(fd, 0o600)
        now = time.monotonic()
        if deadline is None:
            wait = TASKS_LOCK_WAIT_S if wait_s is None else wait_s
            deadline = now + wait
        else:
            wait = max(0.0, deadline - now)
        if not _flock_until(fd, deadline, check_interrupt):
            holder = ""
            with contextlib.suppress(OSError, UnicodeError):
                text = os.pread(fd, 256, 0).decode("ascii").strip()
                if re.fullmatch(r"pid=[0-9]+ operation=[A-Za-z0-9_<>]{1,100}", text):
                    holder = f"; держатель: {text}"
            raise HwRunError(f"замок задач занят другим запуском: ждали {wait:.0f} с{holder}; повторите попытку позже")
        with contextlib.suppress(OSError):
            caller = sys._getframe(1)
            while caller.f_code.co_filename == contextlib.__file__:  # with или ExitStack.enter_context
                caller = caller.f_back
            operation = caller.f_code.co_name[:100]
            metadata = f"pid={os.getpid()} operation={operation}\n".encode("ascii", errors="replace")
            os.pwrite(fd, metadata, 0)
            os.ftruncate(fd, len(metadata))
        yield
    finally:
        os.close(fd)


def _resolve_owner(explicit: str | None) -> str | None:
    """Владелец задания: --owner, затем HW_RUN_OWNER, затем автоопределение по оболочке
    сессии — тот же определитель, что у плагина и журнала (auto_owner из общего мотора:
    claude:, agy:, codex:, orca:). Других источников нет. Явное значение мимо формата —
    отказ; автоматическое имя из сессии мимо формата — владелец просто не определён.
    Значения в отказ не повторяются."""
    candidate = explicit if explicit is not None else os.environ.get("HW_RUN_OWNER")
    if candidate is None:
        return auto_owner()
    if not OWNER_RE.fullmatch(candidate):
        raise TaskOwnerRefused({"error": f"owner не подходит формату {OWNER_RE.pattern}",
                                "hint": "hw-run task --owner <язык:имя>"})
    return candidate


def _resolve_task_owner(task_id: str | None, owner: str | None) -> tuple[str | None, str | None]:
    """Формат task-id и owner и связка «задача требует владельца»; отказ до любых файлов."""
    if task_id is not None and not TASK_ID_RE.fullmatch(task_id):
        raise TaskOwnerRefused({"error": f"task-id не подходит формату {TASK_ID_RE.pattern}",
                                "hint": "hw-run task --task-id <id> --owner <язык:имя>"})
    resolved = _resolve_owner(owner)
    if task_id is not None and resolved is None:
        raise TaskOwnerRefused({"error": "task-id требует владельца",
                                "hint": "передай --owner <язык:имя> или задай HW_RUN_OWNER"})
    return task_id, resolved


def _refuse_foreign_board_claim(task_id: str | None, owner: str | None, prompt: str) -> None:
    """Инцидент 10.12, раунд 3 PR #796 (решение A): hw-run task не стартует, если
    промпт/бриф упоминает сущность ЖИВОЙ заявки hw-board другого владельца — то же
    правило совпадения, что у PreToolUse-гейта Agent/Task (общий модуль
    tools/hw-peers/hw_peers.py). Проверка стоит после чтения --prompt-file (тот же
    read_prompt_file и та же рабочая папка, что у запуска) и до резерва слота:
    разбор Bash-команд гейту больше не нужен. Ошибка чтения доски или модуля —
    пропуск со строкой в stderr (fail-open), не отказ."""
    if hw_peers is None:
        print("hw-run: заявка hw-board не проверена (нет tools/hw-peers)", file=sys.stderr)
        return
    _, resolved_owner = _resolve_task_owner(task_id, owner)  # формат и связка — как у запуска
    try:
        claim = hw_peers.foreign_claim_in_text(prompt, resolved_owner or "")
    except Exception as exc:
        print(f"hw-run: заявка hw-board не проверена ({type(exc).__name__}: {str(exc)[:100]})",
              file=sys.stderr)
        return
    if claim is not None:
        raise HwRunError(hw_peers.claim_conflict_reason(claim["entity"], claim["owner"]))


def _effective_job_owner(job_dir: Path, fallback: str | None) -> str | None:
    try:
        owner = read_json(job_dir / "owner.json").get("owner")
    except (OSError, ValueError, AttributeError):
        return fallback
    return owner if isinstance(owner, str) and owner.strip() else fallback


def _busy_task_or_folder(*, task_id: str | None, owner: str | None,
                         task_mode: str, workdir: Path) -> dict | None:
    """Отказ, если идущее задание уже держит эту задачу (другой владелец) или эту папку
    (implementation). Идущие — те, что hw-run list считает running (list_jobs, с её
    восстановлением состояния); правило папки то же, что _busy_job плагина: два review
    рядом можно. В отказе описывается держатель; промпт и env туда не попадают."""
    target = os.path.realpath(workdir)
    for entry in list_jobs():
        if entry.get("state") != "running" and not (
            entry.get("state") == "lost" and entry.get("survivors_unverified")
        ):
            continue
        holder = entry["job_id"]
        try:
            request = read_json(jobs_root() / holder / "request.json")
        except (OSError, ValueError):
            request = entry
            if entry.get("state") != "lost" and not isinstance(entry.get("workdir"), str):
                return {"error": "не читается запрос идущего задания", "job_id": holder,
                        "hint": f"hw-run status {holder}"}
        holder_owner = _effective_job_owner(jobs_root() / holder, request.get("owner"))
        if (task_id is not None and request.get("task_id") == task_id
                and holder_owner is not None and holder_owner != owner):
            return {"error": "задача уже у другого владельца", "job_id": holder,
                    "task_id": task_id, "owner": holder_owner,
                    "agent": request.get("agent"), "hint": f"hw-run status {holder}"}
        holder_dir = request.get("workdir")
        if not isinstance(holder_dir, str):
            if entry.get("state") == "lost":
                continue
            return {"error": "не читается папка идущего задания", "job_id": holder,
                    "hint": f"hw-run status {holder}"}
        if os.path.realpath(holder_dir) != target:
            continue
        holder_mode = request.get("task_mode")
        if task_mode != "implementation" and holder_mode != "implementation":
            continue  # два review рядом можно
        return {"error": "папка занята идущим заданием", "job_id": holder,
                "task_id": request.get("task_id"), "owner": holder_owner,
                "agent": request.get("agent"), "hint": f"hw-run status {holder}"}
    return None


def _handoff_note(note: str | None, check_interrupt) -> dict:
    if note is None:
        return {"note": None}
    path = Path(note)
    try:
        is_file = path.is_file()
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            raise
        is_file = False
    if not is_file:
        return {"note": redact_secrets(note)[:512]}
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(64 * 1024), b""):
            check_interrupt()
            digest.update(chunk)
    return {"note_path": redact_secrets(note), "note_sha256": digest.hexdigest()}


def _append_handoff(journal: Path, record: dict) -> None:
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    journal.parent.mkdir(parents=True, exist_ok=True)
    handle = private_file(journal, exclusive=False, buffering=0)
    try:
        os.fchmod(handle.fileno(), 0o600)
        end = handle.seek(0, os.SEEK_END)
        try:
            if handle.write(line) != len(line):
                raise OSError(errno.EIO, "short handoff journal write")
            os.fsync(handle.fileno())
        except (Exception, KeyboardInterrupt):
            handle.truncate(end)  # tasks_lock excludes another handoff append
            raise
    finally:
        # The synced append is the commit; closing the unbuffered handle cannot undo it.
        with contextlib.suppress(OSError):
            handle.close()


def handoff_task(task_id: str, to: str, from_owner: str | None, note: str | None, reason: str | None,
                 *, check_interrupt) -> dict:
    _resolve_task_owner(task_id, to)
    to_owner = _resolve_owner(to)
    current = _resolve_owner(from_owner)  # adoption may wait for the sender; do not hold its task lock
    note_fields = _handoff_note(note, check_interrupt)
    deadline = time.monotonic() + HANDOFF_LOCK_WAIT_S
    with tasks_lock(deadline=deadline, check_interrupt=check_interrupt), contextlib.ExitStack() as locks:
        candidates = []
        for job in sorted(jobs_root().glob("job-*")):
            # A retry can temporarily move status.json while holding its job lock.
            if not ((job / "request.json").exists() or (job / "status.json").exists()):
                continue
            try:
                # task_id is fixed after request creation, itself guarded by tasks_lock.
                request = read_json(job / "request.json")
                if isinstance(request, dict) and request.get("task_id") != task_id:
                    continue
            except (OSError, ValueError):
                pass  # fail closed for an unreadable active request; first check its status
            try:
                locks.enter_context(job_lock(job, deadline=deadline, check_interrupt=check_interrupt))
            except (FileNotFoundError, NotADirectoryError):
                continue  # pruned during enumeration
            candidates.append(job)

        active = []
        owners = set()
        check_interrupt()
        for job in candidates:
            try:
                entry = _job_status(job, already_locked=True)
            except (FileNotFoundError, NotADirectoryError):
                continue
            if entry.get("state") != "running" and not (
                entry.get("state") == "lost" and entry.get("survivors_unverified")
            ):
                continue
            request = read_json(job / "request.json")
            if request.get("task_id") == task_id:
                active.append(job)
                owner = _effective_job_owner(job, request.get("owner"))
                if owner is not None:
                    owners.add(owner)
        holder = sorted(owners)[0] if owners else None
        ids = [job.name for job in active]
        if len(owners) > 1 or (holder is not None and current != holder):
            error = ("задача принадлежит другому владельцу" if from_owner is not None
                     else "задача принадлежит живому чужому оркестратору")
            raise TaskOwnerRefused({"ok": False, "error": error, "task_id": task_id,
                                    "owner": holder, "job_ids": ids})
        actual_from = holder if holder is not None else from_owner
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        record = {"ts": ts, "task_id": task_id, "from_owner": actual_from,
                  "to_owner": to_owner, "job_ids": ids, **note_fields,
                  "reason": redact_secrets(reason) if reason is not None else None}
        fields = {"owner": to_owner, "handed_off_from": actual_from, "handed_off_at": ts}
        journal = jobs_root().parent / "handoffs.jsonl"
        backup_tag = f".handoff-{uuid.uuid4().hex}"
        backups: dict[Path, Path | None] = {}
        modified: list[Path] = []
        keep_backups = False
        try:
            check_interrupt()
            for job in active:
                for name in ("owner.json", "request.json", "status.json"):
                    path = job / name
                    data = {} if name == "owner.json" else read_json(path)
                    backup = job / f"{backup_tag}-{name}"
                    # Register the backup before linking; write_json replaces the inode.
                    backups[path] = backup
                    try:
                        os.link(path, backup, follow_symlinks=False)
                    except FileNotFoundError:
                        if name != "owner.json":
                            raise
                        backups[path] = None
                    check_interrupt()
                    modified.append(path)
                    write_json(path, {**data, **fields})
                    check_interrupt()
            check_interrupt()
            # From the start of append through receipt, SIGINT cannot undo a synced commit.
            _append_handoff(journal, record)
        except BaseException:
            keep_backups = True
            recovery_failed = False
            for path in reversed(modified):
                backup = backups[path]
                try:
                    if backup is None:
                        path.unlink(missing_ok=True)
                    else:
                        os.replace(backup, path)
                except OSError:
                    recovery_failed = True
            if recovery_failed:
                raise HwRunError(f"неполный откат передачи; резервные файлы {backup_tag}-* в каталогах заданий")
            keep_backups = False
            raise
        finally:
            if not keep_backups:
                for backup in backups.values():
                    if backup is not None:
                        with contextlib.suppress(OSError):
                            backup.unlink(missing_ok=True)
        return {"ok": True, "task_id": task_id, "from_owner": actual_from,
                "to_owner": to_owner, "job_ids": ids, "journal": str(journal)}


def _answer_verdict(answer: str | None) -> str | None:
    """Вердикт проверки ответа — общий разбор hw_verdict (строгий путь: слово засчитывается
    как сказано, «ПРИНЯТО с заметками» — принятие). Ожидаемого SHA у наблюдения нет: промпт —
    свободный текст, и hw-run не знает, какой SHA ревьюер обязан назвать; поэтому принимающий
    итог «accept» здесь невозможен (задача #185, круг 5) — максимум «return». «Вердикт» в середине
    ответа, в эхе промпта, неизвестное слово и испорченный ответ — None (наблюдение, не зачёт)."""
    if not answer:
        return None
    try:
        parsed = hw_verdict.parse_verdict(answer, strict=True)
    except hw_verdict.VerdictError:
        return None
    return "return" if parsed["verdict"] == hw_verdict.RETURNED else None


def list_jobs() -> list[dict]:
    root = jobs_root()
    if not root.exists():
        return []
    jobs = []
    for job in sorted(root.glob("job-*")):
        if not (job / "status.json").exists():
            continue
        try:
            status = job_status(job)
            try:
                request = read_json(job / "request.json")
            except (OSError, ValueError):
                request = status
            jobs.append({"job_id": job.name, **status,
                         "owner": _effective_job_owner(job, request.get("owner"))})
        except (FileNotFoundError, NotADirectoryError):
            continue  # запись убрали во время листинга: показываем остальные, не роняя весь list
    return jobs


def cancel_job(job: Path) -> dict:
    status = job_status(job)
    with job_lock(job):
        status = read_json(job / "status.json")
        if status.get("state") not in ("running", "starting"):
            return status
        # «starting» отменяется наравне с running: раннер видит cancelled до запуска агента.
        _write_job_status(job, {**status, "state": "cancelled"})
    # The runner sees "cancelled" on its next poll and kills the group; this covers a dead runner.
    # A running status without pid (between-attempts publish) has nothing to kill: the runner's
    # poll stops the agent.
    pid = status.get("pid")
    verified = pid is None or kill_group(int(pid), expect_start=status.get("pid_start"))
    if not verified:
        with job_lock(job):
            status = read_json(job / "status.json")
            _write_job_status(job, {**status, "survivors_unverified": True})
    return read_json(job / "status.json")


# --- смена модели у идущего задания pi (docs: README tools/hw-run, «Смена модели на месте») -----


def _refuse(text: str) -> tuple[int, str]:
    return 2, f"ОТКАЗ: {text}"


def _switch_target(job_agent: str, key: str) -> tuple[str, dict]:
    """Ключ обязан лежать в моделях агента pi из roster.yaml и пройти реестр models.yaml: провайдер
    берётся у того агента, чей это ключ, а не у агента задания. Платный маршрут отклоняется."""
    check_identifiers(key, None)
    roster = _load_roster(Path(os.environ.get("HW_RUN_ROSTER", DEFAULT_ROSTER)))["models"]
    agents = [e["id"] for e in roster if isinstance(e, dict) and isinstance(e.get("id"), str)
              and (e.get("hw_run") or {}).get("cli") == "pi"]
    agents.sort(key=lambda name: name != job_agent)  # сначала агент самого задания
    refusal = None
    for agent in agents:
        try:
            block = model_registry().family_block(roster_entry(agent)["hw_run"])
        except (HwRunError, model_registry().RegistryError):
            continue
        if key not in (block.get("models") or {}):
            continue
        try:
            plan = _resolve_plan(agent, key)
        except HwRunError as exc:
            refusal = refusal or str(exc).split(". Добавить: ", 1)[0].split(". Включить: ", 1)[0]
            continue
        if "deepseek" in str(plan["provider"]).lower():
            refusal = refusal or "платный провайдер deepseek: только с согласия владельца"
            continue
        return agent, plan
    raise HwRunError(refusal or "ключа нет среди моделей агентов pi в roster.yaml")


def _switch_plan(job_agent: str, key: str, *, named: str | None = None,
                 reason: str | None = None, task_mode: str | None = None,
                 review: tuple | None = None) -> dict:
    """Проверка смены по ростеру: ключ pi-исполнителя, не платный, окно не исчерпано. Зовут и команда
    switch, и исполнитель задания (файл запроса ему не указ). Уровень итоговой модели считает
    effort_choice из исходного запроса. review — объявление ревю задания из его request.json
    (автор, риски, модель автора): смена модели ревьюера проходит ту же проверку, что и запуск
    (ADR 0002), семейства цели и автора — по их фактическим моделям; отказ — HwRunError, смена не
    выполняется. Возвращает план или HwRunError."""
    agent, _rough = _switch_target(job_agent, key)
    # смена модели ревю с признаками риска тоже не едет на не проверенную откатом версию (PR-4)
    plan = resolve_plan(agent, key, named, effort_reason=reason, task_mode=task_mode, adopt=True,
                        confirmed_only=_risk_review(review))
    if task_mode in ("review", "implementation"):
        # роль запускаемой модели — та же, что у прямого запуска (владелец 30.11): смена модели
        # идущего задания правила не обходит (luna не становится ревьюером сменой)
        _check_route(plan, None, task_mode)
    if review is not None:
        try:
            _check_review_plan(plan["agent"], review, plan)
        except hw_scores.ScoresError as exc:
            raise HwRunError(f"смена на {key}: {exc}") from exc
    data = live_limits.snapshot()
    state = live_limits.assess(plan.get("quota"), data)
    limit = (live_limits.reason(plan.get("quota"), data) if state["limited"] else None) \
        or hw_limits.reason(plan["quota_key"], hw_limits.active())
    if limit:
        raise HwRunError(f"лимит у {plan['provider']}: {limit}")
    return plan


def switch_job(job_id: str, key: str, *, wait_s: float = hw_switch.REPLY_WAIT_S):
    """Положить запрос смены модели файлом и дождаться ответа владельца задания. Возвращает (код, строка)."""
    if not SAFE_ID_RE.fullmatch(job_id or ""):
        return _refuse("имя задания не разобрано")
    job = jobs_root() / job_id
    try:
        request, status = read_json(job / "request.json"), job_status(job)
    except (OSError, ValueError):
        return _refuse("нет такого задания")
    if status.get("state") != "running":
        return _refuse(f"задание уже кончилось (состояние {status.get('state')})")
    if "review_admission" in request:
        return _refuse("exact reviewer cannot be switched")
    if "advisor_source_vendor" in request:
        return _refuse("exact advisor cannot be switched")
    agent = request.get("agent")
    try:
        cli = (roster_entry(agent).get("hw_run") or {}).get("cli")
    except HwRunError:
        cli = None
    if cli != "pi":
        return _refuse(f"смена на месте только у pi; программа {cli or '?'} не принимает команды у идущего разового запуска")
    if not status.get("rpc"):
        return _refuse(f"задание запущено в старом режиме (разовый запуск, {hw_switch.ENV_ONESHOT}); смена недоступна")
    record, record_error = hw_switch.read_record(job)  # счётчик замен — из записи задания, раньше всего
    if record_error is not None:
        return _refuse(record_error)
    if record is not None and record.get("count", 1) >= 1:
        return _refuse(hw_switch.SECOND_SWITCH)
    old_key = status.get("model_key") or request.get("model_key")
    # О ревью заявлено в request.json задания — смена проходит ту же проверку ревьюера (ADR 0002),
    # со всеми моделями автора, если они там названы (включая смены модели у цели --reviews).
    author, risks = request.get("reviews_author"), request.get("review_risk")
    author_model = request.get("reviews_author_model")
    author_models = request.get("reviews_author_models")
    switched = bool(request.get("reviews_author_switched"))
    raw_entries = request.get("reviews_author_entries")
    author_entries = (
        tuple((item[0], tuple(m for m in item[1] if isinstance(m, str) and m), bool(item[2]))
              for item in raw_entries
              if isinstance(item, list) and len(item) == 3 and isinstance(item[0], str)
              and isinstance(item[1], list))
        if isinstance(raw_entries, list) else None)
    review = ((author, list(risks),
               author_model if isinstance(author_model, str) and author_model else None,
               tuple(m for m in author_models if isinstance(m, str) and m)
               if isinstance(author_models, list) else None,
               switched, author_entries)
              if isinstance(author, str) and author and isinstance(risks, list) else None)
    try:
        _switch_plan(agent, key, named=request.get("effort_named"), reason=request.get("effort_reason"),
                     task_mode=request.get("task_mode"), review=review)
    except HwRunError as exc:
        return _refuse(str(exc))
    try:
        owner = _resolve_owner(None)
    except TaskOwnerRefused:
        owner = None
    ident = uuid.uuid4().hex[:12]
    try:  # атомарно: чужой запрос не затирается
        hw_switch.create_private_json(job / hw_switch.REQUEST, {
            "id": ident, "to_key": key,
            "by": owner or "hw-run:unattributed", "at": time.time(),
            "expires_at": time.time() + wait_s + 1.0})
    except FileExistsError:
        return _refuse("предыдущий запрос смены ещё обрабатывается")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            reply = read_json(hw_switch.reply_path(job, ident))
        except (OSError, ValueError):
            reply = None
        if reply and reply.get("request_id") == ident and "ok" in reply:
            if reply["ok"]:
                turn = reply.get("from_turn")
                when = f"с хода {turn}" if isinstance(turn, int) else "номер хода вступления назовут итоги смен"
                return 0, (f"hw-run switch: {job_id}: модель {reply.get('from') or old_key} -> {reply['to']}, "
                           f"{when}; процесс и контекст те же")
            return _refuse(str(reply.get("reason") or "замена не принята"))
        if job_status(job).get("state") != "running":
            return _refuse("задание кончилось до ответа")
        time.sleep(0.1)
    # Файл запроса не трогаем: между сверкой id и удалением он мог смениться на чужой. Просроченный
    # запрос исполнитель задания сам выбросит (expires_at); взятый ранее обработает как обычно.
    record, _ = hw_switch.read_record(job)
    if record is not None:  # смена отправлена, но ход с целью ещё не пришёл
        return 1, (f"ОТКАЗ: смена на {record['to']} отправлена, ожидает подтверждения ходом; "
                   f"смотри hw-run status {job_id}")
    return 1, f"ОТКАЗ: нет ответа за {wait_s:g} с; запрос просрочится сам, смотри hw-run status {job_id}"


# --- CLI --------------------------------------------------------------------------------------


def _finite_timeout(name: str, value: float | None, *, optional: bool = False) -> float | None:
    """Сроки task: только конечные числа ≥ 0; NaN/inf/отрицательные — отказ до плана и argv."""
    if value is None:
        return None if optional else 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise HwRunError(f"{name}: конечное число ≥ 0")
    return float(value)


def _slot_wait_arg(name: str, value: float) -> float:
    """Ожидание слота аккаунта: конечное число секунд 0–7200; иное — отказ до создания задания
    (значение не повторяется: может быть секретом)."""
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 <= value <= SLOT_WAIT_MAX_S):
        raise HwRunError(f"{name}: конечное число секунд 0–{SLOT_WAIT_MAX_S}")
    return float(value)


def build_parser() -> argparse.ArgumentParser:
    """CLI-парсер hw-run целиком; отдельно от main, чтобы плагин и его тест-сторож
    (FAIL-04) сверяли список флагов подкоманды `task` с тем, что принимает ядро."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    handoff = sub.add_parser("handoff")
    handoff.add_argument("--task-id", required=True)
    handoff.add_argument("--to", required=True)
    handoff.add_argument("--from", dest="from_owner")
    handoff.add_argument("--note")
    handoff.add_argument("--reason")
    handoff.add_argument("--json", action="store_true")
    task = sub.add_parser("task")
    task.add_argument("--agent", required=True,
                      help="агент из roster или auto: авто-выбор связки (агент+модель+уровень) "
                           "по лестнице и оценкам, как hw-run suggest; только --task-mode "
                           "implementation, квитанция — поле selection")
    task.add_argument("--model", help="model key from the agent's roster hw_run.models, or any id the canonical "
                      "registry (models.yaml) enables for that program; unknown ids are refused")
    task.add_argument("--effort", help="effort level from that model's roster efforts")
    task.add_argument("--effort-reason", help="почему выбран явный уровень (пишется в журнал задания); "
                                              "явный max без причины даёт предупреждение в плане")
    task.add_argument("--fast-ok", action="store_true", help="owner explicitly authorized high-token fast/ultrafast mode")
    task.add_argument("--timeout", type=float, default=None,
                      help="optional wall-clock fuse in seconds; default: none (the job is watched "
                           "for progress instead)")
    task.add_argument("--stall-timeout", type=float, default=STALL_TIMEOUT_S,
                      help=f"stop the job after this many seconds with no visible progress "
                           f"(0 turns the watch off; default {STALL_TIMEOUT_S})")
    task.add_argument("--start-timeout", type=float, default=30)
    task.add_argument("--slot-wait", type=float, default=SLOT_WAIT_S,
                      help=f"сколько секунд ждать свободный слот аккаунта перед запуском: 0 — отказ "
                           f"сразу, если занято; допустимо 0–{SLOT_WAIT_MAX_S}, по умолчанию {SLOT_WAIT_S}. "
                           f"Время старта программы (--start-timeout) к ожиданию слота не относится")
    task.add_argument("--workdir", help="owned task worktree; required for implementation")
    task.add_argument("--school", "--preset", default=DEFAULT_SCHOOL,
                      help="школа задания: ecc, ub, matt или poteto (docs/HW_RUN_PRESETS.md); без флага ecc. "
                           "--preset — прежнее имя флага на переходный период")
    task.add_argument("--kit", default=DEFAULT_KIT,
                      help="комплект запуска (#666): full — прежнее поведение (argv без изменений, "
                           "без флага), bare — узкий контекст у pi: без AGENTS.md/CLAUDE.md, скиллов "
                           "и MCP, с гардрейлами и ponytail в промпте; ради экономии, не ради "
                           "безопасности (docs/adr/0001). Чужое имя и программа без комплекта — отказ")
    task.add_argument("--kit-reason", default=None,
                      help="причина выбора узкого комплекта (ADR 0001): строка до 256 знаков без "
                           "управляющих символов; обязательна с --kit bare, пишется в журнал запуска "
                           "рядом с kit (kit_reason) и в квитанцию")
    task.add_argument("--task-mode", choices=("review", "implementation"),
                      help="task intent under native permissions; not a sandbox guarantee")
    task.add_argument("--kind",
                      help="вид работы: bugfix, feature, refactor, review, check, docs, infra, data, "
                           "chore, research, council, render (отрисовка: Blender, Figma, Canva); "
                           "тип задачи для лестницы выводится из него, если --task-type не задан "
                           "(чужое значение — отказ без повтора: значение может быть секретом)")
    task.add_argument("--task-type", choices=hw_scores.TASK_TYPES,
                      help="тип задачи для оценки связки; выводится из вида работы, если тип не задан "
                           "(иначе implementation → code, review → review)")
    task.add_argument("--task-id", help="задача задания " + TASK_ID_RE.pattern +
                      "; идущая задача у другого владельца — отказ (код 2)")
    task.add_argument("--reviews", help="id проверяемого задания-правки (mode implementation): вердикт ревьюера "
                      "из итога (Вердикт: ПРИНЯТО/ВОЗВРАТ) сам записывается к нему файлом в папке задания и "
                      "kind: verdict (source: review), если HEAD копии ревью (head_start) равен head_end задания, "
                      "не менялся за время ревью, а копия цели на конце чистая (check.dirty); "
                      "без ручного `hw-run score`; только у задания-ревью, не вместе с --write. Объявляет ревю "
                      "правки (ADR 0002): автор и его модель берутся из квитанции задания, риск — из неё или из "
                      "--review-risk, ревьюер того же семейства, что автор, — отказ до запуска")
    task.add_argument("--owner", help="владелец <язык:имя> " + OWNER_RE.pattern +
                      "; по умолчанию HW_RUN_OWNER, затем по оболочке сессии "
                      "(claude:, agy:, codex:, orca:)")
    task.add_argument(
        "--write", action="store_true", help="compatibility alias for --task-mode implementation"
    )
    task.add_argument("--prompt-file", help="read the prompt from a regular file (no FIFO/link)")
    task.add_argument("--no-check", action="store_true",
                      help="не запускать объявленную проверку (.hw-run/check.json) после задания-правки; "
                           "в итоге check.status = skipped")
    task.add_argument("--reviews-author", help="агент-автор правки под ревью из roster: обязателен, едва о "
                      "ревью заявлено (этот флаг, --reviews-author-model, --review-risk, вид работы "
                      "--kind review|check или --task-type review|check); с --reviews JOB берётся из квитанции "
                      "задания, а заданный флаг обязан с ней совпадать; проверка "
                      "ревьюера по признакам риска и семейству (ADR 0002), только с --task-mode review")
    task.add_argument("--reviews-author-model",
                      help="модель, с которой фактически работал автор: id из реестра models.yaml (не токен "
                           "усилия); семейства автора — семейства этой модели. Без флага — консервативно все "
                           "семейства моделей, которые агент-автор может запустить; автор вне hw-run "
                           "(запуск строкой launch) — отказ, и с флагом тоже: модель автора не проверить")
    task.add_argument("--review-author-families", metavar="VENDOR[,VENDOR…]",
                      help="all author vendors for an exact hw-review route; no substitution, retry or switch")
    task.add_argument("--opus-unavailable", action="store_true", help="declare why Neon may replace Opus for GPT high risk")
    task.add_argument("--review-risk", help="признаки риска правки через запятую: "
                      ",".join(hw_scores.REVIEW_RISKS) + "; пустое значение — отказ, а не «нет риска»")
    task.add_argument("prompt", nargs="?")
    task.add_argument("--plan-only", action="store_true",
                      help="показать план запуска — что получит исполнитель: argv, оверлей окружения, преамбулу "
                           "и её размер в байтах, поля журнала (квитанции) — и выйти с кодом 0; ни CLI, ни "
                           "папки задания, ни проверок допуска запуска (квота, занятость задачи и папки, песочница)")
    task.add_argument("--claude-worker-reason", default=None,
                      help="почему воркер claude (haiku/sonnet) запускается правками — последний резерв (ADR 0004): "
                           "строка до 256 знаков без управляющих символов, пишется в журнал запуска (claude_worker_reason); "
                           "без неё прямой запуск воркера claude в implementation отказывает кодом 2, замена при "
                           "исчерпании лестницы идёт и без неё; доля таких запусков за 7 дней ≤ 10%% — проверяется всегда")
    task.add_argument("--json", action="store_true",
                      help="вывод task всегда JSON; флаг принят для единообразия с другими подкомандами")
    for name in ("status", "cancel"):
        sub.add_parser(name).add_argument("job")
    result_cmd = sub.add_parser("result")
    result_cmd.add_argument("job")
    result_cmd.add_argument("--recollect-proof", action="store_true",
                            help="разовый пересбор доказательства автора (#978) у закончившегося "
                                 "failed-задания: наблюдённые модели — из собственного сохранившегося "
                                 "stdout задания тем же сборщиком, что у раннера; квитанция "
                                 "переписывается один раз с пометкой recollected. Уже собранное "
                                 "доказательство и отсутствие наблюдений — отказ, статус задания "
                                 "не меняется (failed — код выхода 1)")
    switch_cmd = sub.add_parser(
        "switch", help="сменить модель у идущего задания pi без остановки (rpc)",
        description="Меняет модель у идущего задания pi на месте: процесс и контекст те же, уже начатый ход "
                    "доходит на старой модели, следующие идут на новой. Ключ берётся из roster.yaml (модели "
                    "агентов pi) и проходит models.yaml; платный провайдер и исчерпанное окно отклоняются. "
                    "Ровно одна замена на задание, без исключений. Для codex, cursor-agent, opencode "
                    "и agy смены на месте нет. Старый разовый режим pi возвращает переменная "
                    + hw_switch.ENV_ONESHOT + "=1.")
    switch_cmd.add_argument("job")
    switch_cmd.add_argument("--model-key", required=True, help="ключ модели из roster.yaml (агенты pi)")
    switch_cmd.add_argument("--wait", type=float, default=hw_switch.REPLY_WAIT_S, help="сколько секунд ждать ответа")
    list_cmd = sub.add_parser("list")
    list_cmd.add_argument("--task", help="только задания этой задачи (task-id)")
    prune_cmd = sub.add_parser(
        "prune", help="свернуть и удалить старые записи заданий (stdout/scratch, затем записи)",
        description="Свёртка (по умолчанию старше 7 суток: stdout.txt и scratch; stderr.txt остаётся; квитанции "
                    "остаются) и удаление (по умолчанию старше 30 суток) завершённых заданий. "
                    "Незавершённые задания, _diffs, записи под открытыми PR (живой связанный workdir) "
                    "и всё вне формата job-* не трогаются. Сроки — в $XDG_CONFIG_HOME/hw-run/jobs.json.")
    prune_cmd.add_argument("--dry-run", action="store_true",
                           help="показать, что будет сделано, ничего не меняя")
    limits_cmd = sub.add_parser("limits", help="действующие блоки квоты и ручной сброс")
    limits_cmd.add_argument('--json', action='store_true')
    limits_cmd.add_argument("action", nargs="?", choices=("clear",))
    limits_cmd.add_argument("pool", nargs="?")
    models_cmd = sub.add_parser("models", help="показать доступность моделей по реестрам и обзору")
    models_cmd.add_argument("--agent")
    models_cmd.add_argument("--json", action="store_true")
    models_cmd.add_argument("--all", action="store_true", help="добавить допустимые по runtime пары вне списка агента")
    models_cmd.add_argument("--refresh", action="store_true",
                            help="опросить каталоги программ и записать обзор моделей (models_discovered.json)")
    models_cmd.add_argument("--probe", action="store_true",
                            help="пробы новых версий разрешённых семейств, по одному короткому запросу на модель, "
                                 "не чаще раза в сутки, в пустом read-only каталоге под pasta + bwrap. "
                                 "С --agent — только для связки этого агента, с проверкой его квоты")
    models_cmd.add_argument("--clear-demote", nargs=3, metavar=("СЕМЕЙСТВО", "ПРОГРАММА", "МОДЕЛЬ"),
                            help="снять автоматический откат подъёма версии (решение владельца): "
                                 "запись clear в promotions.jsonl, версия снова поднимается, "
                                 "ночная проверка её больше не трогает")
    # Оценка связок «агент + модель + уровень» (docs/HW_RUN_SCORES.md): verdict/stats/suggest.
    score_cmd = sub.add_parser("score", help="дописать вердикт ревью задания в хранилище оценок; "
                                              "--reconcile — сверить задания с слитыми PR")
    score_cmd.add_argument("job", nargs="?", help="id задания (без --reconcile)")
    score_cmd.add_argument("--verdict", choices=("accept", "return"), help="вердикт ревью (без --reconcile)")
    score_cmd.add_argument("--owner", choices=("good", "bad"), help="пометка владельца, весит ×2")
    score_cmd.add_argument("--chain", help="общий id цепочки возвратов; без него считают по job")
    score_cmd.add_argument("--reconcile", action="store_true",
                           help="вердикты из независимого источника: задания-правки окна с веткой и "
                                "коммитом сверяются с PR их веток (gh pr list, чтение); accept — "
                                "последнему заданию слитого PR, return — более ранним кругам, "
                                "остальное без записи с причиной; accept: pr_merge, return: pr_sequence")
    score_cmd.add_argument("--days", type=int, default=None,
                           help="--reconcile: окно в днях (по умолчанию 14)")
    score_cmd.add_argument("--dry-run", action="store_true", help="--reconcile: только показать решения, ничего не записывая")
    score_cmd.add_argument("--gh-limit", type=int, default=None,
                           help="--reconcile: максимум вызовов gh pr list за запуск (по умолчанию 40), "
                                "в пределах общего бюджета хоста; сверх — причина budget")
    score_cmd.add_argument("--json", action="store_true", help="--reconcile: сводка машинночитаемым JSON")
    council_cmd = sub.add_parser(
        "council", help="записать совет или отменить его решение (хранилище оценок)",
        description="Совет (#672): совещание нескольких моделей по дорогой развилке. Запись — в "
                    "хранилище оценок scores.jsonl тем же механизмом, что вердикты; тексты вопроса "
                    "и итога не пишутся — только sha256 вопроса и решение строкой до 120 знаков. "
                    "Отложенная оценка качества — через scoring.council_hold_days в `hw-run stats`. "
                    "Подробнее — docs/HW_RUN_SCORES.md, раздел «Советы».")
    council_sub = council_cmd.add_subparsers(dest="council_sub", required=True)
    council_rec = council_sub.add_parser(
        "record", help="записать совет: вопрос, состав, время, токены, итог и слепые оценки председателя")
    council_rec.add_argument("file", help="JSON-объект совета (без ts и kind) в обычном файле ≤16 КБ; "
                                          "'-' — stdin")
    council_rev = council_sub.add_parser(
        "revoke", help="отменить решение совета записью council_revoked (обратно не берётся)")
    council_rev.add_argument("council_id", help="id совета из записи")
    council_rev.add_argument("--reason", required=True,
                             help="почему решение больше не действует (обязательна, до 256 знаков)")
    stats_cmd = sub.add_parser("stats", help="таблица оценок и долей запусков по моделям")
    stats_cmd.add_argument("--repo", help="только задания этой репы")
    stats_cmd.add_argument("--days", type=int, default=None,
                           help="окно в днях: сводка задач stats — 30, отчёт --report — 14 (аудит П7)")
    stats_cmd.add_argument("--json", action="store_true")
    stats_cmd.add_argument("--report", action="store_true",
                           help="понятный отчёт за период вместо таблицы (решение владельца 23.11)")
    stats_cmd.add_argument("--with-prs", action="store_true",
                           help="отчёту: посчитать «влито» из merged PR (один вызов gh на репозиторий)")
    stats_cmd.add_argument("--accepted-work", action="store_true",
                           help="с --report: расход по задачам с подтверждённым слиянием")
    stats_cmd.add_argument("--until", help="--accepted-work: конец набора в ISO 8601 с часовым поясом")
    stats_cmd.add_argument("--follow-up-until",
                           help="--accepted-work: учёт следующих попыток и слияний до этой даты ISO 8601")
    stats_cmd.add_argument("--out", help="отчёту: записать markdown/JSON в файл вместо stdout")
    suggest_cmd = sub.add_parser("suggest", help="подсказать связку по лестнице и оценкам; ничего не запускает")
    suggest_cmd.add_argument("--kind", choices=hw_scores.WORK_KINDS,
                             help="вид работы (#662): подсказать связку исполнитель+комплект+школа "
                                  "по накопленным оценкам; при малой выборке — явная пометка и полный "
                                  "комплект; ничего не запускает")
    suggest_cmd.add_argument("--task-type", choices=hw_scores.TASK_TYPES,
                             help="тип задачи: подсказать связку исполнителя по лестнице "
                                  "(не вместе с --kind; один из флагов обязателен)")
    suggest_cmd.add_argument("--returns", type=int, default=0,
                             help="число возвратов цепочки; N ≥ 2 — следующая по лестнице")
    suggest_cmd.add_argument("--task-mode", choices=("review", "implementation"),
                             help="совместимый флаг с hw-run task: implementation ничего не "
                                  "меняет; review — только с ревью-типом, конфликт — отказ")
    suggest_cmd.add_argument("--prefer-speed", action="store_true",
                             help="среди связок выше порога качества выбрать быструю (скорость сравнивается внутри типа задачи)")
    suggest_cmd.add_argument("--json", action="store_true", help="только с --kind: машинночитаемый JSON вместо строк")
    preset_suggest = sub.add_parser("preset-suggest",
                                    help="подсказать школу по признакам задачи (имя команды — прежнее); "
                                         "ничего не запускает")
    preset_suggest.add_argument("--uncertain", action="store_true", help="требования не до конца ясны")
    preset_suggest.add_argument("--needs-adr", action="store_true", help="нужна спека или ADR")
    preset_suggest.add_argument("--multi-zone", action="store_true", help="правка затронет несколько зон кода")
    preset_suggest.add_argument("--sessions", type=int, help="число сессий правки; больше одной — matt")
    preset_suggest.add_argument("--new-boundary", action="store_true", help="новая граница модулей или архитектура")
    preset_suggest.add_argument("--contested-design", action="store_true", help="спорный дизайн без готового решения")
    preset_suggest.add_argument("--risk", help="риски через запятую: " + ",".join(SCHOOL_RISKS))
    preset_suggest.add_argument("--json", action="store_true", help="машинночитаемый JSON вместо строки")
    review_pick = sub.add_parser("review-pick",
                                 help="подсказать ревьюера по признакам риска и автору (ADR 0002); "
                                      "ничего не запускает")
    review_pick.add_argument("--author", required=True,
                             help="агент-автор правки из roster: без --author-model — консервативно все семейства "
                                  "моделей, которые он может запустить; автор вне hw-run (запуск строкой launch) — "
                                  "отказ: модель автора не проверить")
    review_pick.add_argument("--author-model",
                             help="модель, с которой фактически работал автор: id из реестра models.yaml "
                                  "(не токен усилия); семейства автора — семейства этой модели")
    review_pick.add_argument("--risk", help="признаки риска через запятую: "
                             ",".join(hw_scores.REVIEW_RISKS) + "; пустое значение — отказ")
    review_pick.add_argument("--kind",
                             help="вид работы задания ревью (по умолчанию " + hw_scores.REVIEW_KIND_DEFAULT
                                  + "; выбор среди допустимых делает статистика вердиктов по виду)")
    review_pick.add_argument("--codex-limit", action="store_true",
                             help="Codex на лимите: замена классом Codex — sol-pi (ADR 0002)")
    review_pick.add_argument("--json", action="store_true", help="машинночитаемый JSON вместо строки")
    advise_cmd = sub.add_parser(
        "advise", help="единый read-only советник по исходной Оболочке (ADR 0003)",
        description="Советник для Оболочек (встроенный fable или кросс-семейный маршрут из "
                    "scoring.advisor) строго в read-only режиме review и без искажения долей/оценок.",
    )
    advise_cmd.add_argument("--shell", choices=("claude", "agy", "codex"),
                            help="исходная Оболочка (по умолчанию по переменным сессии)")
    advise_cmd.add_argument("--fallback", action="store_true",
                            help="для claude обойти встроенный fable и запустить внешний Astra")
    advise_cmd.add_argument("--agent", help="явный кросс-семейный советник из roster")
    advise_cmd.add_argument("--effort", help="уровень рассуждения (из рецепта выбранного советника)")
    advise_cmd.add_argument("--workdir", help="каталог проекта (по умолчанию текущий)")
    advise_cmd.add_argument("--prompt-file", help="прочитать запрос из обычного файла")
    advise_cmd.add_argument("--timeout", type=float, default=None)
    advise_cmd.add_argument("--stall-timeout", type=float, default=STALL_TIMEOUT_S)
    advise_cmd.add_argument("--start-timeout", type=float, default=30)
    advise_cmd.add_argument("--task-id")
    advise_cmd.add_argument("--owner")
    advise_cmd.add_argument("--plan-only", action="store_true",
                            help="показать выбранного советника и план запуска без старта процесса")
    advise_cmd.add_argument("--json", action="store_true")
    advise_cmd.add_argument("prompt", nargs="?")
    events_cmd = sub.add_parser("events", help="журнал проблем hw-run")
    events_sub = events_cmd.add_subparsers(dest="events_cmd", required=True)
    ev_summary = events_sub.add_parser("summary", help="сводка по журналу за окно часов")
    ev_summary.add_argument("--hours", type=float, default=24.0)
    ev_summary.add_argument("--json", action="store_true", help="машиночитаемый JSON (иначе краткий текст)")
    ev_timing = events_sub.add_parser("timing", help="время сопоставимых успешных запусков")
    ev_timing.add_argument("--agent", required=True, help="id агента в журнале")
    ev_timing.add_argument("--model", required=True, help="ключ модели в журнале")
    ev_timing.add_argument("--mode", required=True, choices=("implementation", "review"))
    ev_timing.add_argument("--kind", required=True, choices=hw_scores.WORK_KINDS)
    ev_timing.add_argument("--hours", type=float, default=168.0)
    ev_timing.add_argument("--json", action="store_true")
    night_cmd = sub.add_parser("night", help="ночной цикл улучшения (дедлайн 06:00 Europe/Paris)")
    night_cmd.add_argument("--deadline-in", help="дедлайн через N s/m/h/d вместо 06:00 Paris, например 15m")
    night_cmd.add_argument("--worker-cmd", help="подменный исполнитель для учений: строка команды, cwd — worktree")
    night_cmd.add_argument("--dry-run", action="store_true", help="без push и PR")
    night_cmd.add_argument("--max-iterations", type=int, default=None,
                           help="потолок итераций за ночь (по умолчанию 4)")
    night_cmd.add_argument("--repo", help="рабочий git-чекоут (иначе ключ repo в %s/hw-run/night.json)" % "${XDG_CONFIG_HOME:-~/.config}")
    duties_cmd = sub.add_parser(
        "duties", help="реестр регулярных дел: run — выполнить созревшие, check — сторож",
        description="Один декларативный реестр регулярных дел (config/regular-duties.yaml "
                    "чекоута). Своего планировщика нет: созревшие дела выполняет ночной цикл — "
                    "`hw-run night` в начале цикла вызывает `hw-run duties run`. "
                    "`hw-run duties check` — сторож просрочек: сверяет реестр с отметками "
                    "результатов и шлёт новые тревоги в сток (по умолчанию `orca worktree set "
                    "--comment … --unread`); одно сообщение на набор новых тревог, с 22:00 до "
                    "07:00 Europe/Paris не-прод тревоги копятся до утра, prod — сразу.")
    duties_sub = duties_cmd.add_subparsers(dest="duties_sub", required=True)
    duties_run = duties_sub.add_parser("run", help="выполнить созревшие дела с таймаутом, записать состояние")
    duties_run.add_argument("--registry", help="путь реестра (по умолчанию config/regular-duties.yaml чекаута)")
    duties_run.add_argument("--state-dir", help="каталог состояния (по умолчанию %s/hw-run/duties)" % "${XDG_STATE_HOME:-~/.local/state}")
    duties_check = duties_sub.add_parser("check", help="тревоги сторожа: печать в stderr и сток; stdout оставлен стоку")
    duties_check.add_argument("--registry", help="путь реестра (по умолчанию config/regular-duties.yaml чекаута)")
    duties_check.add_argument("--state-dir", help="каталог состояния (по умолчанию %s/hw-run/duties)" % "${XDG_STATE_HOME:-~/.local/state}")
    duties_check.add_argument("--sink-cmd", help="подставная команда стока: строка, текст тревог добавляется "
                          "последним аргументом; по умолчанию — sink реестра (orca worktree set)")
    health_cmd = sub.add_parser(
        "health", help="страница здоровья агентной системы: сбор источников, index.html и health.json, "
                       "дайджест в карточку Orca",
        description="Страница здоровья (TruthSource #192): возвраты ревью, долг заметок, просрочки "
                    "реестра, размер памяти, gbrain — каждый источник со своим as_of и статусом "
                    "ok | нет данных | устарело; пустой или недоступный источник показывается как "
                    "«нет данных: причина», никогда как 0. Пишет $XDG_STATE_HOME/hw-run/health/ "
                    "(index.html, health.json, атомарно) и кладёт краткий дайджест (≤ 1500 знаков, "
                    "без --unread: это не тревога) в карточку Orca папки выпуска. Сбой записи "
                    "карточки — код 1, но файлы уже записаны.")
    health_cmd.add_argument("--json", action="store_true", help="машинночитаемый отчёт вместо дайджеста")
    health_cmd.add_argument("--no-card", action="store_true", help="не трогать карточку Orca")
    health_cmd.add_argument("--card-show-cmd", help="подставная команда чтения карточки (вывод как orca worktree show --json)")
    health_cmd.add_argument("--card-cmd", help="подставная команда карточки: строка, дайджест добавляется "
                          "последним аргументом; по умолчанию orca worktree set на карточку "
                          "папки выпуска (health_page.CARD_SELECTOR)")
    health_cmd.add_argument("--notes-cmd", help="подставная команда notes_debt: строка, заменяет "
                          "`python3 tools/hw-run/notes_debt.py`; к ней добавляются count --repo R --json")
    health_cmd.add_argument("--repos", help="репозитории долга заметок через запятую "
                          "(по умолчанию health_page.DEFAULT_REPOS)")
    health_cmd.add_argument("--home", help="корень ~ для путей ~/.claude (подмена в тестах)")
    health_cmd.add_argument("--registry", help="путь реестра (по умолчанию config/regular-duties.yaml чекаута)")
    brief_cmd = sub.add_parser(
        "review-brief", help="бриф ревьюера: порог и метка строгого пути, ничего не запускает",
        description="Порог и формат находок — один источник, config/review-threshold.md чекаута; "
                    "уровень строгого пути вычисляется по изменённым файлам "
                    "(`git diff --name-only B...S`) против config/strict-paths.yaml: совпал glob "
                    "или слово в пути — строгий (полная проверка). Координатор может только "
                    "поднять уровень (--level strict); --level normal на строгом — отказ с кодом 3 "
                    "и без брифа. Ошибка git — код 2 и без брифа: молча «обычный» нельзя.")
    brief_cmd.add_argument("--workdir", required=True, help="рабочий git-чекоут кандидата")
    brief_cmd.add_argument("--base", required=True, help="база сравнения: коммит или ветка (например origin/main)")
    brief_cmd.add_argument("--sha", required=True, help="SHA кандидата, полный")
    brief_cmd.add_argument("--level", choices=("strict", "normal"),
                           help="решение координатора поверх вычисленного: только поднять")
    brief_cmd.add_argument("--json", action="store_true", help="машиночитаемый JSON вместо текста")
    next_cmd = sub.add_parser(
        "next", help="следующий шаг ветки по записям ревью; читает и печатает, ничего не запускает",
        description="Считает шаг ветки по квитанции HEAD и отметкам возвратов ветки (hw-review): "
                    "review (вердикта нет, возвраты ниже предела), fix (ВОЗВРАТ: обычный путь — "
                    "всего 1, строгий — 1–2; либо упал CI — любая проверка, hw-merge "
                    "необязательную тоже не пропустит — или обязательная SKIPPED), decide (обычный "
                    "путь, всего 2 — упростить или разделить), park (3 и больше без ПРИНЯТО на "
                    "HEAD), wait (ПРИНЯТО, --pr не дан, CI идёт или ещё не начался) и merge (ПРИНЯТО, CI зелёный на том "
                    "же SHA, голова PR равна HEAD; слияние выполняет и окончательно проверяет "
                    "hw-merge). Уровень пути — как у review-brief, --level strict только поднимает. "
                    "CI читается gh pr view и только при --pr. Код 0 — шаг назван, 2 — unknown: "
                    "папка грязная, база не найдена, запись повреждена, gh не ответил.")
    next_cmd.add_argument("--workdir", required=True, help="рабочий git-чекоут кандидата")
    next_cmd.add_argument("--pr", type=int, help="номер PR: с ним читается CI через gh")
    next_cmd.add_argument("--repo", help="owner/name для gh (по умолчанию удалённый чекаута)")
    next_cmd.add_argument("--level", choices=("strict",), help="поднять уровень пути до строгого")
    next_cmd.add_argument("--json", action="store_true", help="машиночитаемый JSON вместо текста")
    notes_cmd = sub.add_parser(
        "notes-pass", help="еженедельный разбор долга заметок (#190): отметки и PR силами модели",
        description="По каждому репозиторию с задачей долга (метка review-notes-debt): "
                    "отметить закрытое слитыми PR notes-pass и старше --max-age-days, "
                    "потом — если открытых осталось не меньше --min-notes и нет открытого "
                    "PR notes-pass — клон, модель (по умолчанию Claude Code с Haiku, "
                    "инструменты Read/Edit/Glob/Grep), детерминированная проверка путей "
                    "(строгий путь, .github/, тесты, CI — PR не открывается) и draft-PR. "
                    "Код 0 — сбоев нет, 1 — есть сбой репозитория, 2 — вход не разбирается.")
    notes_cmd.add_argument("--owner", help="владелец GitHub: репозитории = открытые задачи "
                                           "с меткой review-notes-debt")
    notes_cmd.add_argument("--repos", help="репозитории явно: A/B,C/D (вместо --owner)")
    notes_cmd.add_argument("--min-notes", type=int, default=5,
                           help="порог запуска модели (по умолчанию 5)")
    notes_cmd.add_argument("--max-age-days", type=int, default=60,
                           help="срок жизни заметки (по умолчанию 60)")
    notes_cmd.add_argument("--dry-run", action="store_true",
                           help="только отчёт: без записей и без модели")
    notes_cmd.add_argument("--json", action="store_true", help="отчёт JSON в stdout")
    notes_cmd.add_argument("--model-cmd", help="подмена запуска модели (строка команды)")
    notes_cmd.add_argument("--gh-cmd", default="gh", help="подмена gh (для тестов)")
    return parser


def _daily_prune() -> None:
    """Свёртка и удаление старых записей заданий при старте задания, не чаще раза
    в сутки (hw_prune). Чистка не ждёт общий замок и не меняет исход запуска:
    любой её сбой — строка в stderr, задание стартует как шло."""
    try:
        import hw_prune  # лениво: тот же каталог, цикл разорван ленивым import hw_run
        hw_prune.prune_jobs(time.time(), daily_gate=True)
    except Exception as exc:
        # Обрыв stderr при печати предупреждения тоже не должен мешать старту.
        with contextlib.suppress(Exception):
            print(f"hw-run warning: чистка старых записей пропущена ({type(exc).__name__})", file=sys.stderr)


ADVISE_SHELLS = ("claude", "agy", "codex")


def resolve_advise_shell(shell: str | None = None) -> str:
    if shell is not None:
        if shell not in ADVISE_SHELLS:
            raise HwRunError(f"неизвестная Оболочка: допустимы {', '.join(ADVISE_SHELLS)}")
        return shell
    view = hw_run_view()
    found = view.current_shell()
    if found and found[0] in ADVISE_SHELLS:
        return found[0]
    auto = view.auto_owner()
    if isinstance(auto, str):
        prefix = auto.partition(":")[0]
        if prefix in ADVISE_SHELLS:
            return prefix
    raise HwRunError("не удалось определить исходную Оболочку; укажи --shell claude|agy|codex")


def _check_advisor_route(plan: dict, source_vendor: str) -> None:
    reg = model_registry()
    vendors = reg.vendor_of_model(plan["resolved_model_id"])
    if (source_vendor not in hw_scores.review_author_vendors() or len(vendors) != 1
            or not vendors <= hw_scores.review_author_vendors() or source_vendor in vendors):
        raise HwRunError("советник: нужно подтверждённое другое вендорское семейство (ADR 0003)")
    entry = {"id": plan["agent"], **roster_entry(plan["agent"])}
    role_reason = hw_scores.route_refusal(entry, "review", "review", model=plan["resolved_model_id"])
    if role_reason is not None:
        raise HwRunError(f"советник {plan['agent']} не допущен к режиму review — {role_reason}")


def pick_advisor(
    shell: str | None = None, *, agent: str | None = None, fallback: bool = False,
    effort: str | None = None, records: list[dict] | None = None, now: float | None = None,
) -> dict:
    src = resolve_advise_shell(shell)
    roster = _load_roster(Path(os.environ.get("HW_RUN_ROSTER", DEFAULT_ROSTER)))
    cfg = ((roster.get("scoring") or {}).get("advisor") or {}).get(src) or {}
    source_vendor = str(cfg.get("source_vendor") or src)
    builtin_name = cfg.get("builtin")
    if agent is None:
        records, now = _auth_records_now(records, now)
    if (not fallback and builtin_name and (agent is None or agent == builtin_name)
            and (agent is not None or not hw_scores.auth_excluded(str(builtin_name), records, now))):
        return {
            "shell": src,
            "source_vendor": source_vendor,
            "advisor": str(builtin_name),
            "builtin": True,
            "cross_family": True,
            "mode": "review",
            "work_kind": "council",
        }
    def _validate(cand: str) -> dict:
        plan = resolve_plan(cand, effort=effort, task_mode="review")
        _check_advisor_route(plan, source_vendor)
        if reason := hw_scores._reviewer_quota_refusal(plan):
            raise HwRunError(reason)
        return {
            "shell": src,
            "source_vendor": source_vendor,
            "advisor": plan["agent"],
            "builtin": False,
            "cross_family": True,
            "plan": plan,
        }

    if agent is not None:
        return _validate(agent)
    reasons: list[str] = []
    for cand in cfg.get("candidates") or ():
        if hw_scores.auth_excluded(str(cand), records, now):
            reasons.append(f"{cand}: сбой входа (auth) без успешного запуска")
            continue
        try:
            found = _validate(str(cand))
            plan = found["plan"]
            if plan["cli"] == "hermes":
                raise HwRunError(hw_scores.PAID_REPLACEMENT_ONLY)
            if hw_scores.catalog_gone(plan["cli"], plan.get("provider"), (plan["resolved_model_id"],), now):
                raise HwRunError(hw_scores.CATALOG_GONE)
            return found
        except HwRunError as exc:
            reasons.append(f"{cand}: {exc}")
    raise HwRunError("нет доступного кросс-семейного советника для Оболочки " + src
                     + (f" ({'; '.join(reasons)})" if reasons else ""))


def _run_advise(args: argparse.Namespace) -> tuple[int, dict]:
    if bool(args.prompt) and bool(args.prompt_file):
        raise HwRunError("give the prompt either as text or with --prompt-file")
    if not args.plan_only and not (args.prompt or args.prompt_file):
        raise HwRunError("give the prompt either as text or with --prompt-file")
    # Запрос читается и проверяется до выбора советника и встроенного маршрута (ревью #741):
    # пустой --prompt-file не получает status ok ни на одном маршруте.
    prompt = (args.prompt if args.prompt is not None
              else (read_prompt_file(args.prompt_file) if args.prompt_file else "advise"))
    if "\0" in prompt:
        raise HwRunError("prompt contains NUL (\\0); CLI argv cannot include it")
    if not prompt.strip():
        raise HwRunError("prompt is empty; give the task text")
    auth_records, auth_now = _auth_records_now(None, None) if args.agent is None else (None, None)
    chosen = pick_advisor(args.shell, agent=args.agent, fallback=args.fallback, effort=args.effort,
                          records=auth_records, now=auth_now)
    if chosen["builtin"]:
        out = {
            "status": "ok",
            **chosen,
            "note": "встроенный советник Оболочки; внешний запуск только с --fallback",
        }
        return 0, out
    timeout = _finite_timeout("--timeout", args.timeout, optional=True)
    stall_timeout = _finite_timeout("--stall-timeout", args.stall_timeout)
    start_timeout = _finite_timeout("--start-timeout", args.start_timeout)
    meta = {k: chosen[k] for k in ("shell", "source_vendor", "advisor", "builtin", "cross_family")}
    # У advise нет своего --slot-wait: ожидание слота, как и раньше, — его --start-timeout.
    options = dict(effort=args.effort, timeout_s=timeout, stall_timeout_s=stall_timeout,
                   start_timeout_s=start_timeout, slot_wait_s=start_timeout,
                   workdir=args.workdir, write=False, task_mode="review",
                   kind="council", task_id=args.task_id, owner=args.owner,
                   advisor_source_vendor=chosen["source_vendor"], auth_records=auth_records, auth_now=auth_now)
    if args.plan_only:
        return 0, {**plan_task(chosen["advisor"], prompt, **options), **meta}
    result = run_task(chosen["advisor"], prompt, post_check=False, **options)
    facts = confined_review_facts(result)
    vendors = set(facts["vendor_families"])
    if (not facts["read_only_verified"] or len(vendors) != 1 or chosen["source_vendor"] in vendors
            or not vendors <= hw_scores.review_author_vendors()):
        meta["cross_family"] = False
        result = {**result, "answer": ""}
        if result["status"] == "ok":
            result.update(status="failed", reason="advisor_unverified")
    out = {**result, **meta, "review_facts": facts}
    return (0 if out.get("status") == "ok" else 1), out


def _risk_list(value: str | None) -> list[str]:
    """Признаки риска из значения флага через запятую (task --review-risk, review-pick --risk).
    Флаг без значения не теряет факт объявления: пустая строка и пустой элемент остаются в списке
    и получают отказ с причиной (review_risk_gates), а не читаются как «риска нет»."""
    return [] if value is None else value.split(",")


def main(argv: list[str] | None = None) -> int:
    rest = list(sys.argv[1:]) if argv is None else list(argv)
    if rest[:1] == ["outcomes"]:
        import hw_outcome_cli
        return hw_outcome_cli.main(rest[1:], state_dir() / "outcomes")
    if rest[:1] == ["notes-pass"]:
        # Один разбор и один контракт вывода с notes_pass.py: ошибка аргумента — rc 2 и
        # {"status": "usage_error"} при --json, без эха значений (находка Codex на 51d5050f).
        import notes_pass  # лениво: разбор нужен только по команде
        return notes_pass.main(rest[1:])
    if rest[:1] == ["review-inbox"]:
        # Тот же приём: разбор и контракт вывода живут в самом модуле ящика замечаний.
        import review_inbox  # лениво: ящик нужен только по команде
        return review_inbox.main(rest[1:])
    parser = build_parser()
    args = parser.parse_args(rest)
    if args.cmd == "events" and args.events_cmd == "timing" and not 0 < args.hours < float("inf"):
        parser.error("--hours must be finite and positive for events timing")
    if args.cmd != "handoff":
        return _run_command(args)
    interrupted = False

    def on_interrupt(*_):
        nonlocal interrupted
        interrupted = True

    def check_interrupt():
        if interrupted:
            raise HwRunError("передача прервана")

    # Do not let SIGINT escape between a filesystem call and its bookkeeping or receipt.
    old_handler = signal.signal(signal.SIGINT, on_interrupt)
    try:
        result = _run_command(args, check_interrupt=check_interrupt)
        sys.stdout.flush()
        return result
    finally:
        signal.signal(signal.SIGINT, old_handler)


def _run_command(args: argparse.Namespace, *, check_interrupt=None) -> int:
    t0 = time.time()
    try:
        if args.cmd == "handoff":
            out = handoff_task(args.task_id, args.to, args.from_owner, args.note, args.reason,
                               check_interrupt=check_interrupt)
        elif args.cmd == "task":
            if args.school not in SCHOOLS:
                # Отказ до всего: ни папки задания, ни чтения промпта; значение не повторяется.
                print(json.dumps({"error": "неизвестная школа", "known": sorted(SCHOOLS)}, ensure_ascii=False))
                return 2
            if args.kit != DEFAULT_KIT and args.kit not in kits_table():
                # Как и школа: до чтения --prompt-file и до чистки старых записей.
                print(json.dumps({"error": "неизвестный комплект",
                                  "known": sorted({DEFAULT_KIT, *kits_table()})}, ensure_ascii=False))
                return 2
            reason_problem = _kit_reason_problem(args.kit_reason)
            if reason_problem is not None:
                # Как и комплект: до чтения --prompt-file; значение причины не повторяется —
                # в ней может быть секрет.
                print(json.dumps({"error": f"--kit-reason: {reason_problem}"}, ensure_ascii=False))
                return 2
            if args.kit != DEFAULT_KIT and not args.kit_reason:
                # Узкий комплект — только явный выбор оркестратора С ЗАПИСЬЮ причины (ADR 0001).
                print(json.dumps({"error": "узкий комплект требует --kit-reason: причина выбора "
                                            "пишется в журнал запуска (docs/adr/0001)"},
                                 ensure_ascii=False))
                return 2
            reason_problem = _kit_reason_problem(args.claude_worker_reason)
            if reason_problem is not None:
                # Как и причина комплекта: до чтения --prompt-file; значение не повторяется.
                print(json.dumps({"error": f"--claude-worker-reason: {reason_problem}"}, ensure_ascii=False))
                return 2
            if args.kind is not None and args.kind not in hw_scores.WORK_KINDS:
                # Как и пресет: до чтения --prompt-file и до чистки старых записей.
                print(json.dumps({"error": "вид работы должен быть одним из",
                                  "known": list(hw_scores.WORK_KINDS)}, ensure_ascii=False))
                return 2
            if args.reviews is not None:  # #663: вердикт ревью пишется сам, отказ до папки задания
                if args.write or args.task_mode == "implementation":
                    raise HwRunError("--reviews дописывает вердикт ревью и бывает только у задания-ревью: "
                                     "убери --write/--task-mode implementation или --reviews")
                # цель — задание-правка с head_end (иначе ScoresError → отказ с причиной); путь,
                # remote и корневой коммит копии идентичностью не служат: привязка одна — по SHA из
                # квитанций (#663, круг 4)
                hw_scores.review_target(args.reviews)
            if bool(args.prompt) == bool(args.prompt_file):
                raise HwRunError("give the prompt either as text or with --prompt-file")
            args.timeout = _finite_timeout("--timeout", args.timeout, optional=True)
            args.stall_timeout = _finite_timeout("--stall-timeout", args.stall_timeout)
            args.start_timeout = _finite_timeout("--start-timeout", args.start_timeout)
            args.slot_wait = _slot_wait_arg("--slot-wait", args.slot_wait)
            prompt = args.prompt or read_prompt_file(args.prompt_file)
            if "\0" in prompt:
                raise HwRunError("prompt contains NUL (\\0); CLI argv cannot include it")
            _refuse_foreign_board_claim(args.task_id, args.owner, prompt)
            if args.write or args.task_mode == "implementation":
                problem = prior_art_problem(prompt)
                if problem is not None:
                    raise HwRunError(problem)
                if task_names_no_path(prompt):  # решение владельца 24.12.2026: не отклоняет запуск
                    print(TASK_FILES_HELP, file=sys.stderr)
            task_options = dict(
                effort=args.effort, effort_reason=args.effort_reason, model=args.model, timeout_s=args.timeout,
                stall_timeout_s=args.stall_timeout, start_timeout_s=args.start_timeout,
                slot_wait_s=args.slot_wait,
                workdir=args.workdir, write=args.write, task_mode=args.task_mode, task_type=args.task_type, kind=args.kind,
                task_id=args.task_id, owner=args.owner, school=args.school, kit=args.kit, kit_reason=args.kit_reason, fast_ok=args.fast_ok,
                reviewed_job_id=args.reviews,
                reviews_author=args.reviews_author,
                review_risk=_risk_list(args.review_risk),
                review_author_families=(args.review_author_families.split(",")
                                        if args.review_author_families is not None else None),
                opus_unavailable=args.opus_unavailable,
                reviews_author_model=args.reviews_author_model,
                claude_worker_reason=args.claude_worker_reason,
            )
            if args.plan_only:
                out = plan_task(args.agent, prompt, **task_options)  # план: ни чистки записей, ни запуска
            else:
                _daily_prune()  # до запуска: раз в сутки, без ожидания замка, сбой не мешает старту
                out = run_task(args.agent, prompt, post_check=not args.no_check, **task_options)
        elif args.cmd == "switch":
            code, line = switch_job(args.job, args.model_key, wait_s=args.wait)
            print(line)
            return code
        elif args.cmd == "list":
            try:
                current = _resolve_owner(None)
            except TaskOwnerRefused:
                current = None  # list не отказывает из-за владельца: mine просто false
            jobs = list_jobs()
            if args.task is not None:
                jobs = [entry for entry in jobs if entry.get("task_id") == args.task]
            for entry in jobs:
                entry["mine"] = current is not None and entry.get("owner") == current
            out = {"jobs": jobs}
        elif args.cmd == "limits":
            if args.action == "clear":
                if not args.pool or not hw_limits.SAFE_KEY.fullmatch(args.pool):
                    raise HwRunError("limits clear требует корректное имя запаса или модели")
                if not hw_limits.clear(args.pool):
                    raise HwRunError("limits.json не записан; блок не снят")
            elif args.pool:
                raise HwRunError("limits: для снятия блока используй clear")
            if args.action == 'clear':
                out = {'limits': hw_limits.active()}
            else:
                data = live_limits.snapshot(cache=False)  # public inspection is read-only
                if args.json:
                    out = {'snapshot': data, 'limits': hw_limits.active()}
                    try:  # расход платного API hermes (issue #1124): месяц, потолок, заданий
                        out['hermes_spend'] = spend_cap.summary()
                    except spend_cap.SpendError as exc:
                        out['hermes_spend'] = {'error': str(exc)}
                else:
                    entries = _load_roster(Path(os.environ.get('HW_RUN_ROSTER', DEFAULT_ROSTER)))['models']
                    jobs = live_limits.running_jobs(jobs_root(), alive=pid_alive)
                    lines = live_limits.render(data, entries, jobs=jobs).splitlines()
                    lines += [f"block {key} until {value['reset_date']}" for key, value in hw_limits.active().items()]
                    lines += spend_cap.display_lines()  # потрачено/осталось/задания, ! при 50 и 80 %
                    print(limits_text(lines))
                    out = None
        elif args.cmd == "models":
            log: list[str] = []
            if args.clear_demote:
                import models_discovered  # лениво: записи подъёмов трогает только --clear-demote
                try:
                    log += models_discovered.clear_promotion(*args.clear_demote)
                except (OSError, ValueError) as exc:
                    raise HwRunError(f"откат не снят: {exc}") from exc
            if args.refresh or args.probe:
                import models_discovered  # лениво: программы опрашивает только --refresh/--probe
                try:
                    if args.refresh:
                        log += models_discovered.refresh()
                    if args.probe:
                        log += models_discovered.probe(args.agent)
                except (OSError, ValueError, RecursionError) as exc:  # имя типа: путь и значения не повторяются
                    raise HwRunError(f"обзор моделей не записан ({type(exc).__name__})") from exc
            with model_registry().snapshot():  # после --refresh и --probe: они реестр меняют
                rows = available_models(args.agent, all_models=args.all)
                discovery, discovery_lines = _models_discovery(args.agent, log)
            if args.json:
                out = {"models": rows, "discovery": discovery}
            else:
                for row in rows:
                    if row['model'] is None:
                        print(f"{row['agent']} | {row['reason']}")
                    else:
                        # источник — только у модели по умолчанию агента: рецепт или обзор после пробы
                        source = {'discovered': ' | обнаружена+проба', 'registry': ' | реестр'}.get(row.get('source'), '')
                        print(f"{row['agent']} | {row['model']} | enabled={row['enabled']} | "
                              f"declared={row['declared']} | paid={row['paid']} | "
                              f"levels={','.join(row['efforts']) or '-'} | {row['status']}{source}")
                if discovery_lines:
                    print("\n".join(discovery_lines))
                out = None
        elif args.cmd == "score":
            if args.reconcile:
                if args.job or args.verdict or args.owner or args.chain:
                    raise HwRunError("score --reconcile не принимает JOB, --verdict, --owner и --chain")
                out = hw_scores.cmd_reconcile(days=args.days, dry_run=args.dry_run,
                                              gh_limit=args.gh_limit, as_json=args.json)
            else:
                if not args.job or not args.verdict:
                    raise HwRunError("score требует JOB и --verdict accept|return, либо --reconcile")
                if args.dry_run or args.days is not None or args.gh_limit is not None or args.json:
                    raise HwRunError("score: --days, --dry-run, --gh-limit и --json относятся к --reconcile")
                out = hw_scores.cmd_score(args.job, args.verdict, owner=args.owner, chain=args.chain)
        elif args.cmd == "council":
            if args.council_sub == "record":
                out = hw_scores.cmd_council_record(read_council_input(args.file))
            else:
                out = hw_scores.cmd_council_revoke(args.council_id, args.reason)
        elif args.cmd == "stats":
            if (args.accepted_work and not args.report
                    or not args.accepted_work and (args.until is not None or args.follow_up_until is not None)):
                raise HwRunError("границы принятой работы требуют stats --report --accepted-work")
            if args.report:
                hw_scores.cmd_report(days=14 if args.days is None else args.days, out=args.out,
                                     as_json=args.json, with_prs=args.with_prs, repo=args.repo,
                                     accepted_work=args.accepted_work, until=args.until,
                                     follow_up_until=args.follow_up_until)
                out = None
            else:
                out = hw_scores.cmd_stats(repo=args.repo, as_json=args.json,
                                          days=30 if args.days is None else args.days)
        elif args.cmd == "suggest":
            if args.kind and args.task_type:
                raise HwRunError("укажите --kind или --task-type, не оба")
            if args.json and not args.kind:
                raise HwRunError("--json у suggest — только вместе с --kind")
            # --task-mode — совместимый флаг с hw-run task (флаги переносят между командами):
            # implementation ничего не меняет, ревью-тип с режимом правки или тип правок с
            # режимом review — тот же запрет, что у запуска задачи, до подбора связки.
            if args.task_mode is not None:
                declared = (args.task_type if args.task_type is not None
                            else hw_scores.task_type_of_kind(args.kind))
                if declared is not None:
                    if args.task_mode == "implementation" and declared in ("review", "check"):
                        raise HwRunError("ревью идёт в режиме review: --kind review|check и --task-type "
                                         "review|check не сочетаются с --task-mode implementation")
                    if args.task_mode == "review" and declared in ("code", "large"):
                        raise HwRunError("ревью идёт в режиме review: --task-mode review не сочетается "
                                         "с --task-type code|large — suggest советует исполнителя "
                                         "правок; для выбора ревьюера — hw-run review-pick (ADR 0002)")
            if args.kind:
                hw_scores.cmd_suggest_kind(args.kind, returns=args.returns, prefer_speed=args.prefer_speed,
                                           as_json=args.json)  # печатает сам
            elif args.task_type:
                hw_scores.cmd_suggest(args.task_type, returns=args.returns, prefer_speed=args.prefer_speed)  # печатает сам
            else:
                raise HwRunError("укажите --kind <вид работы> или --task-type <тип задачи>")
            out = None
        elif args.cmd == "preset-suggest":
            features = {
                "uncertain": args.uncertain,
                "needs_adr": args.needs_adr,
                "multi_zone": args.multi_zone,
                "sessions": args.sessions,
                "new_boundary": args.new_boundary,
                "contested_design": args.contested_design,
                "risk": [risk for risk in (args.risk.split(",") if args.risk else []) if risk],
            }
            gates = school_risk_gates(features["risk"])  # неизвестный риск — отказ с кодом 2
            school, reason = choose_school(features)
            if args.json:
                # reason без хвоста гейтов: он и так лежит в поле gates; preset — прежнее имя поля
                clean = choose_school({**features, "risk": []})[1]
                print(json.dumps({"school": school, "preset": school, "reason": clean, "gates": gates},
                                 ensure_ascii=False))
            else:
                print(f"{school}: {reason}")
            out = None
        elif args.cmd == "review-pick":
            (route, agent), reason, rejected = hw_scores.pick_reviewer(
                args.author, risks=_risk_list(args.risk), kind=args.kind, codex_limit=args.codex_limit,
                author_model=args.author_model)
            if args.json:
                print(json.dumps({"route": route, "agent": agent, "risks": _risk_list(args.risk),
                                  "kind": args.kind or hw_scores.REVIEW_KIND_DEFAULT,
                                  "reason": reason, "rejected": rejected}, ensure_ascii=False))
            else:
                print(f"hw-run review-pick: ревьюер={agent or route} ({route}) — {reason}")
            out = None  # подсказка напечатана сама
        elif args.cmd == "events":
            if args.events_cmd == "timing":
                data = hw_events.timing(agent=args.agent, model=args.model, mode=args.mode,
                                        kind=args.kind, hours=args.hours)
                format_events = hw_events.format_timing
            else:
                data = hw_events.summary(hours=args.hours)
                format_events = hw_events.format_summary
            if args.json:
                out = data
            else:
                print(format_events(data))
                out = None
        elif args.cmd == "prune":
            import hw_prune  # лениво, как hw_night: чистка нужна только по команде
            out = hw_prune.prune_jobs(time.time(), dry_run=args.dry_run, log_always=True)
        elif args.cmd == "night":
            import hw_night  # лениво: ночной цикл нужен только по команде
            try:
                out = hw_night.cmd_night(args)
            except hw_night.NightBusy:
                raise HwRunError("ночной цикл уже идёт: занят lock в " + str(hw_night.state_dir()))
            except hw_night.NightConfigError as exc:
                raise HwRunError(str(exc))
        elif args.cmd == "duties":
            import hw_duties  # лениво: сторож нужен только по команде
            try:
                if args.duties_sub == "run":
                    out = hw_duties.cmd_run(registry_path=args.registry, state_dir=args.state_dir)
                else:
                    out = hw_duties.cmd_check(registry_path=args.registry, state_dir=args.state_dir,
                                              sink_cmd=args.sink_cmd)
            except hw_duties.DutiesError as exc:
                raise HwRunError(str(exc)) from exc
        elif args.cmd == "health":
            import health_page  # лениво: страница нужна только по команде
            try:
                report = health_page.cmd_health(json_out=args.json, no_card=args.no_card,
                                                card_cmd=args.card_cmd, card_show_cmd=args.card_show_cmd, notes_cmd=args.notes_cmd,
                                                repos=args.repos, home=args.home,
                                                registry_path=args.registry)
            except health_page.HealthError as exc:
                raise HwRunError(str(exc)) from exc
            out = None  # дайджест или JSON напечатала сама команда
            if not report["card"]["ok"]:
                return 1  # карточка не принята; index.html и health.json уже записаны
        elif args.cmd == "review-brief":
            import review_brief  # лениво: бриф нужен только перед ревью
            try:
                review_brief.cmd_brief(workdir=args.workdir, base=args.base, sha=args.sha,
                                       level=args.level, as_json=args.json)
            except review_brief.LevelDemoted as exc:  # до BriefError: подкласс
                print(json.dumps({"status": "refused", "reason": str(exc)}, ensure_ascii=False))
                return 3  # отдельный смысл: не сбой (2), а запрет понижения (ADR 0001)
            except review_brief.BriefError as exc:
                raise HwRunError(str(exc)) from exc
            out = None  # бриф напечатан самой командой
        elif args.cmd == "next":
            import hw_next  # лениво: шаг считается только по команде
            return hw_next.cmd_next(workdir=args.workdir, pr=args.pr, repo=args.repo,
                                    level=args.level, as_json=args.json)
        elif args.cmd == "notes-pass":
            import notes_pass  # лениво: разбор нужен только по команде
            try:
                failures = notes_pass.cmd_notes_pass(
                    owner=args.owner, repos=args.repos, min_notes=args.min_notes,
                    max_age_days=args.max_age_days, dry_run=args.dry_run, as_json=args.json,
                    model_cmd=args.model_cmd, gh_cmd=args.gh_cmd)
            except notes_pass.NotesPassError as exc:
                raise HwRunError(str(exc)) from exc
            if failures:
                return 1  # есть сбой хотя бы одного репозитория
            out = None  # отчёт напечатан самой командой
        elif args.cmd == "advise":
            code, out = _run_advise(args)
            print(json.dumps(out, ensure_ascii=False, indent=1,
                             **({"allow_nan": False} if args.plan_only else {})))
            return code
        else:
            job = jobs_root() / args.job
            if args.cmd == "result":
                out = job_result(job, recollect_proof=args.recollect_proof)
            else:
                out = {"status": job_status,
                       "cancel": cancel_job,
                       }[args.cmd](job)
    except hw_scores.ScoresError as exc:  # конфиг scoring или хранилище: тот же отказ, что и у roster
        refusal = {"status": "refused", "reason": str(exc), "elapsed_s": round(time.time() - t0, 2)}
        print(json.dumps(refusal, ensure_ascii=False))
        return 2
    except TaskOwnerRefused as exc:  # одна JSON-строка с полем error, без промпта и env
        print(json.dumps(exc.payload, ensure_ascii=False))
        return 2
    except QuotaRefused as exc:
        print(json.dumps(exc.payload, ensure_ascii=False))
        return 2
    except ClaudeWorkerRefused as exc:  # воркер claude: причина или доля (ADR 0004) — счёты в JSON
        print(json.dumps(exc.payload, ensure_ascii=False))
        return 2
    except HwRunError as exc:
        refusal = {"status": "refused", "reason": str(exc), "elapsed_s": round(time.time() - t0, 2)}
        print(json.dumps(refusal, ensure_ascii=False))
        return 2
    except Exception as exc:  # the caller always gets a JSON verdict with a duration
        failure = {
            "status": "failed",
            "reason": "launch_error" if isinstance(exc, OSError) else "internal_error",
            "error": type(exc).__name__,  # type only: the message may carry option values
            "elapsed_s": round(time.time() - t0, 2),
        }
        print(json.dumps(failure, ensure_ascii=False))
        return 1
    if out is not None:  # подсказка печатает свою строку сама
        dump_kw = {"ensure_ascii": False, "indent": 1}
        if args.cmd == "task" and getattr(args, "plan_only", False):
            dump_kw["allow_nan"] = False
        print(json.dumps(out, **dump_kw))
    if args.cmd in ("task", "result") and not getattr(args, "plan_only", False):  # план — не итог задания
        return 0 if out.get("status") == "ok" else 1
    return 0


def cli_main() -> int:
    """SIGTERM requests normal supervisor cleanup instead of abandoning its session."""
    global _CLI_TERMINATED
    _CLI_TERMINATED = False
    def terminated(_signum, _frame):
        global _CLI_TERMINATED
        _CLI_TERMINATED = True
    previous = signal.signal(signal.SIGTERM, terminated)
    try:
        return main()
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(cli_main())
