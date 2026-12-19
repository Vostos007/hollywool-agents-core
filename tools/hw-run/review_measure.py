#!/usr/bin/env python3
"""Замер ревью раз в две недели по архиву ответов Codex (TruthSource #191). Архив только читается.

Источники: state-папки архива codex (`*/jobs/task-*.json`; переопределение --state-dir) и
журнал рядом — поле logFile из json, иначе то же имя с .log. Ответ задания — текст после
последней строки «Final output», без метки — весь журнал: методика совпадает с
verdict_replay.py. Слово вердикта — verdict_word: нынешний заголовок «ВЕРДИКТ:» и прежний
английский якорь последней строки (REJECT/CHANGES/RETURN/ACCEPT). Прогон 13–27.11.2026 на
настоящем архиве: 99 вердиктов, 72% возвратов — база 27.11 (74%) считалась по 317
заданиям с финальным ответом и выборке из 40 возвратов, поэтому число вердиктов с ней не
совпадает, а доля близка. Доля «блокирующих» у прежних ответов занижена: в них нет пометок
серьёзности, сравнимы замеры после строгого формата #186. Поле
result.rawOutput намеренно не используется: в архиве встречаются записи с пустым rawOutput
при полном журнале. Задания не дедуплицируются (у каждого своя state-папка).

Время — createdAt (UTC); окно: --since (по умолчанию 14 дней назад) с начала дня UTC
включительно, --until (по умолчанию сейчас) весь свой день включительно — граница окна,
полночь следующего дня, в окно не входит. Рабочая копия задания — workspaceRoot из json,
без поля — имя папки state без хвоста-хеша.

Метрики: вердиктов; возвратов (слово ВОЗВРАТ по hw_verdict.text_verdict или прежний якорь
«Вердикт: REJECT|CHANGES|RETURN» — verdict_word) и доля; блокирующих
возвратов — возврат, у которого hw_verdict.parse_verdict(strict=False) даёт хоть одну
блокирующую находку (после #185 блокирующая = со сценарием), и доля среди возвратов; копий
с 3+ возвратами; возвратов на копию — медиана и максимум по копиям, у которых есть хоть один
возврат (копии без возвратов в этой статистике не участвуют). Ответ без вердикта — не ревью,
в знаменатель не идёт (счётчик «без вердикта»); нечитаемый json или журнал — свой счётчик.

Защитная метрика «поломки после слияния» (прокси): слитые PR (--repos, через подставляемую
команду --gh), чей заголовок начинается с Revert, fix(, fix: или Исправ; ошибка gh или
таймаут — «нет данных» (null), не ноль. Тревога «ужесточить порог»: метрика выросла больше
чем на 50% против прошлого замера (прошлый — из last.json файла состояния; нет файла или
числа — сравнения нет; рост с нуля на любое число — рост). Базовая линия — замер
13–27.11.2026. Цель: доля возвратов ≤ 0.35 и медиана возвратов на копию ≤ 1.

Итог: --json — для страницы здоровья, иначе текст простыми словами. Код выхода 0 и при
тревоге (тревога — поле alert и строка в выводе), 2 — архив не читается вовсе, 1 — состояние
не записалось. last.json пишется атомарно (tmp + os.replace); history.jsonl ограничен самим
скриптом (последние 200 строк): limit в реестре не ставится, потому что потребитель — само
дело — запрещён валидатором реестра, а limit без потребителя он тоже не пропускает.
"""

# ruff: noqa: RUF001, RUF002 -- слова вердикта и подписи кириллицей нарочно.
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_verdict

ARCHIVE = Path(".claude/plugins/data/codex-openai-codex/state")
BASELINE = {
    "window": "2026-11-13..2026-11-27",
    "verdicts": 317,
    "return_share": 0.74,
    "real_break_share": 0.40,
    "copies_3plus": 26,
}
GOAL_RETURN_SHARE = 0.35
GOAL_MEDIAN_RETURNS = 1
DEFAULT_REPOS = "Vostos007/hollywool-agents"
TITLE_PREFIXES = ("Revert", "fix(", "fix:", "Исправ")
GH_TIMEOUT_S = 30
GH_LIMIT = 200
HISTORY_LINES = 200
HASH_TAIL = re.compile(r"-[0-9a-f]{6,}$")


def home() -> Path:
    """Корень агентов: AGENTS_HOME, иначе домашний каталог (как в verdict_replay.py)."""
    return Path(os.environ.get("AGENTS_HOME") or Path.home())


def answer_of(text: str) -> str:
    """Ответ задания — текст после последней строки «Final output»; без метки — весь файл."""
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if "Final output" in lines[i]:
            return "\n".join(lines[i + 1:])
    return text


def copy_label(job_path: Path, obj: dict) -> str:
    """Рабочая копия задания: workspaceRoot из json; нет — имя папки state без хвоста-хеша."""
    root = obj.get("workspaceRoot")
    if isinstance(root, str) and root.strip():
        return root.strip()
    return HASH_TAIL.sub("", job_path.parents[1].name)


def _created(obj: dict) -> datetime | None:
    """createdAt из json — datetime в UTC; нет поля или не разобрать — None."""
    raw = obj.get("createdAt")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


# Прежний якорь ответов Codex до 27.11: последняя непустая строка «Вердикт: REJECT|CHANGES|
# RETURN|ACCEPT» (английское слово). hw_verdict знает из них только ACCEPT; для ЗАМЕРА (не для
# приёмки) остальные три — возврат, иначе почти весь архив до #186 уходит в «без вердикта».
LEGACY_RE = re.compile(r"^\**\s*вердикт\s*:\s*\**\s*(REJECT|CHANGES|RETURN|ACCEPT)\b", re.IGNORECASE)


def verdict_word(answer: str) -> str | None:
    """Слово вердикта для замера: hw_verdict.text_verdict, иначе прежний английский якорь
    последней непустой строки (REJECT/CHANGES/RETURN — ВОЗВРАТ, ACCEPT — ПРИНЯТО)."""
    word = hw_verdict.text_verdict(answer)
    if word is not None:
        return word
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    match = LEGACY_RE.match(lines[-1]) if lines else None
    if match is None:
        return None
    return hw_verdict.ACCEPTED if match.group(1).upper() == "ACCEPT" else hw_verdict.RETURNED


def measure(state_dir: Path, since: datetime, until: datetime) -> dict:
    """Метрики по архиву (только чтение): счётчики и распределение возвратов по копиям."""
    jobs = sorted(state_dir.glob("*/jobs/task-*.json"))
    verdicts = returns = blocking_returns = no_verdict = broken = in_window = 0
    per_copy: Counter[str] = Counter()
    for job_path in jobs:
        try:
            obj = json.loads(job_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            broken += 1
            continue
        created = _created(obj)
        if created is None or not since <= created < until:
            continue
        in_window += 1
        log_file = obj.get("logFile")
        log = Path(log_file) if isinstance(log_file, str) and log_file.strip() \
            else job_path.with_suffix(".log")
        try:
            answer = answer_of(log.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            broken += 1
            continue
        word = verdict_word(answer)
        if word is None:
            no_verdict += 1
            continue
        verdicts += 1
        if word == hw_verdict.RETURNED:
            returns += 1
            per_copy[copy_label(job_path, obj)] += 1
            try:
                parsed = hw_verdict.parse_verdict(answer, strict=False)
            except hw_verdict.VerdictError:
                parsed = None
            if parsed is not None and parsed.get("blocking"):
                blocking_returns += 1
    counts = sorted(per_copy.values())
    return {
        "jobs": len(jobs),
        "jobs_in_window": in_window,
        "verdicts": verdicts,
        "returns": returns,
        "return_share": round(returns / verdicts, 4) if verdicts else None,
        "blocking_returns": blocking_returns,
        "blocking_share_of_returns": round(blocking_returns / returns, 4) if returns else None,
        "copies_with_returns": len(counts),
        "copies_3plus": sum(1 for c in counts if c >= 3),
        "median_returns_per_copy": statistics.median(counts) if counts else None,
        "max_returns_per_copy": counts[-1] if counts else 0,
        "no_verdict": no_verdict,
        "broken": broken,
        "per_copy": dict(per_copy),
    }


def _merged_in(pull: dict, since: datetime, until: datetime) -> bool:
    """mergedAt внутри окна [since, until): поиск gh знает только нижнюю границу."""
    try:
        when = datetime.fromisoformat(str(pull.get("mergedAt")).replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return since <= when < until


def merged_breaks(gh: str, repos: list[str], since: datetime, until: datetime) -> int | None:
    """Слитые в окне PR-поломки (заголовок Revert/fix(/fix:/Исправ) по всем репозиториям;
    любой сбой gh (не нулевой код, таймаут, не JSON) — None: «нет данных», не ноль."""
    since_text = since.strftime("%Y-%m-%d")
    total = 0
    for repo in repos:
        try:
            done = subprocess.run(
                [gh, "pr", "list", "-R", repo, "--state", "merged",
                 "--search", f"merged:>={since_text}",
                 "--json", "number,title,mergedAt", "--limit", str(GH_LIMIT)],
                capture_output=True, text=True, timeout=GH_TIMEOUT_S, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode != 0:
            return None
        try:
            pulls = json.loads(done.stdout)
        except ValueError:
            return None
        if not isinstance(pulls, list):
            return None
        total += sum(1 for p in pulls
                     if isinstance(p, dict) and isinstance(p.get("title"), str)
                     and p["title"].startswith(TITLE_PREFIXES) and _merged_in(p, since, until))
    return total


def previous_breaks(out_dir: Path) -> int | None:
    """Прошлый замер «поломок после слияния» из last.json; нет файла или числа — None."""
    try:
        record = json.loads((out_dir / "last.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    value = record.get("post_merge_breaks")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def alert_of(current: int | None, previous: int | None) -> str | None:
    """Тревога «ужесточить порог»: прокси поломок после слияния вырос больше чем на 50%
    против прошлого замера; сравнить нельзя (нет прошлого или текущего) — тревоги нет."""
    if current is None or previous is None:
        return None
    grew = current > 0 if previous == 0 else current > previous * 1.5
    if not grew:
        return None
    return (f"поломки после слияния выросли больше чем на 50% ({previous} → {current}) — "
            f"рассмотреть ужесточение порога приёмки")


def save_state(out_dir: Path, record: dict) -> None:
    """last.json атомарно (tmp + os.replace) и новая строка в history.jsonl
    (последние 200 строк — ограничение накопителя живёт здесь, не в реестре)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / "last.json.tmp"
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, out_dir / "last.json")
    history = out_dir / "history.jsonl"
    lines: list[str] = []
    if history.exists():
        try:
            lines = [l for l in history.read_text(encoding="utf-8").splitlines() if l.strip()]
        except OSError:
            lines = []
    lines.append(json.dumps(record, ensure_ascii=False))
    history.write_text("\n".join(lines[-HISTORY_LINES:]) + "\n", encoding="utf-8")


def _percent(value: float | None) -> str:
    return "нет данных" if value is None else f"{round(value * 100)}%"


def render_text(record: dict) -> str:
    """Тот же итог простыми словами."""
    window = record["window"]
    post = record["post_merge_breaks"]
    lines = [
        (f"Замер ревью за окно {window['since']}..{window['until']} (UTC): "
         f"вердиктов {record['verdicts']}, возвратов {record['returns']} "
         f"({_percent(record['return_share'])}), из них с блокирующей находкой "
         f"{record['blocking_returns']} ({_percent(record['blocking_share_of_returns'])} среди возвратов)."),
        (f"Без вердикта (не ревью): {record['no_verdict']}; нечитаемых заданий: {record['broken']}."),
        (f"Рабочих копий с возвратами: {record['copies_with_returns']}; с 3+ возвратами: "
         f"{record['copies_3plus']}; возвратов на копию: медиана "
         f"{record['median_returns_per_copy']}, максимум {record['max_returns_per_copy']}."),
        (f"Поломки после слияния (слитые PR Revert/fix/Исправ с {window['since']}): "
         + ("нет данных (gh не ответил)" if post is None else str(post))
         + (f"; прошлый замер: {record['post_merge_breaks_previous']}." if record["post_merge_breaks_previous"] is not None else ".")),
        (f"Цель (возвраты ≤ 35%, медиана возвратов на копию ≤ 1): "
         f"{'достигнута' if record['goal_met'] else 'не достигнута'}."),
    ]
    if record["alert"]:
        lines.append("Тревога: " + record["alert"] + ".")
    return "\n".join(lines)


def _day(text: str) -> datetime:
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError(f"ожидалась дата YYYY-MM-DD, получено {text!r}") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Замер ревью раз в две недели (#191); архив только читается.")
    parser.add_argument("--state-dir", type=Path, default=None,
                        help="корень архива codex (по умолчанию "
                             "AGENTS_HOME/.claude/plugins/data/codex-openai-codex/state)")
    parser.add_argument("--out-dir", type=Path, default=None,
                        help="куда писать last.json и history.jsonl "
                             "(по умолчанию $XDG_STATE_HOME/hw-run/review-measure)")
    parser.add_argument("--since", type=_day, default=None,
                        help="начало окна YYYY-MM-DD (UTC); по умолчанию 14 дней назад")
    parser.add_argument("--until", type=_day, default=None,
                        help="конец окна YYYY-MM-DD (UTC), весь день включительно; по умолчанию сейчас")
    parser.add_argument("--repos", default=DEFAULT_REPOS,
                        help="репозитории через запятую для метрики «поломки после слияния»")
    parser.add_argument("--gh", default="gh",
                        help="команда gh (по умолчанию gh; «false» — заведомо неуспешная)")
    parser.add_argument("--json", action="store_true",
                        help="итог JSON (для страницы здоровья), иначе текст")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    since = args.since or now - timedelta(days=14)
    until = args.until + timedelta(days=1) if args.until else now
    state_dir = args.state_dir or home() / ARCHIVE
    out_dir = args.out_dir \
        or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") \
        / "hw-run" / "review-measure"

    if not state_dir.is_dir() or not list(state_dir.glob("*/jobs/task-*.json")):
        print(f"архив не читается: {state_dir} (*/jobs/task-*.json не найдено)", file=sys.stderr)
        return 2

    metrics = measure(state_dir, since, until)
    repos = [r.strip() for r in args.repos.split(",") if r.strip()]
    since_text = since.strftime("%Y-%m-%d")
    post = merged_breaks(args.gh, repos, since, until)
    prev = previous_breaks(out_dir)
    goal_met = (metrics["return_share"] is not None
                and metrics["return_share"] <= GOAL_RETURN_SHARE
                and metrics["median_returns_per_copy"] is not None
                and metrics["median_returns_per_copy"] <= GOAL_MEDIAN_RETURNS)
    record = {
        "measured_at": now.isoformat(timespec="seconds"),
        "window": {"since": since_text,
                   "until": (until - timedelta(microseconds=1)).strftime("%Y-%m-%d")},
        "jobs": metrics["jobs"],
        "jobs_in_window": metrics["jobs_in_window"],
        "verdicts": metrics["verdicts"],
        "returns": metrics["returns"],
        "return_share": metrics["return_share"],
        "blocking_returns": metrics["blocking_returns"],
        "blocking_share_of_returns": metrics["blocking_share_of_returns"],
        "copies_with_returns": metrics["copies_with_returns"],
        "copies_3plus": metrics["copies_3plus"],
        "median_returns_per_copy": metrics["median_returns_per_copy"],
        "max_returns_per_copy": metrics["max_returns_per_copy"],
        "no_verdict": metrics["no_verdict"],
        "broken": metrics["broken"],
        "post_merge_breaks": post,
        "post_merge_breaks_previous": prev,
        "goal_met": goal_met,
        "alert": alert_of(post, prev),
        "baseline": BASELINE,
    }
    try:
        save_state(out_dir, record)
    except OSError as exc:
        print(f"состояние не записано в {out_dir}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(record, ensure_ascii=False, indent=2) if args.json else render_text(record))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
