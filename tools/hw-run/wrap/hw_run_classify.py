#!/usr/bin/env python3
"""Классификатор исхода задания hw-run для плагина Claude Code.

Только stdlib. Один каталог задания -> ровно одна категория:
launch_error, limit_5h / limit_week / limit_month / limit_unknown, cancelled, degraded, ok.
Категория описывает здоровье обвязки (запуск, лимиты провайдера, деградация
ответа), а не успех самой задачи: hw-run пишет в reason служебные метки
(launch_error, exit_nonzero, stalled…), поэтому любой status != ok с непустым
reason — деградация, а reason=launch_error — ошибка запуска; вердикт задачи живёт
в answer, не в reason.

Файлы задания читаются по fd каталога (openat с O_NOFOLLOW): каталог задания-симлинк
наружу не открывается, файлы за ним не читаются. Текстовые поля (reason,
stderr_tail, answer, stderr.txt) перед любым выводом проходят redact() из
модуля-соседа и обрезаются; сырой текст задания отсюда не выходит. Анализ
признаков идёт по уже очищенному тексту: признаки лимитов и даты при очистке
не теряются.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run_view as view  # noqa: E402 — модуль-сосед, второй copy redact() не пишем

# Признак лимита провайдера; окно ищется рядом с признаком.
LIMIT_MARKERS = ("429", "rate limit", "rate_limit", "quota", "usage limit",
                 "too many requests", "лимит")
_HINT_5H = re.compile(r"five\s+hour|5\s*[-\s]?\s*(?:hours?\b|час\w*|h\b)", re.IGNORECASE)
_HINT_WEEK = re.compile(r"week|недел", re.IGNORECASE)
_HINT_MONTH = re.compile(r"month|месяц", re.IGNORECASE)
# Абсолютный срок: ключевая фраза плюс дата-время (ISO).
_UNTIL_ABS = re.compile(
    r"(?:resets?\s+at|reset\s+at|try\s+again\s+at|retry\s+after)\s*:?\s*"
    r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)",
    re.IGNORECASE,
)
# Относительный срок: «in N minutes|hours|days» — от finished_at, иначе от mtime файла.
_UNTIL_REL = re.compile(r"\bin\s+(\d+)\s+(minutes?|hours?|days?)\b", re.IGNORECASE)
_REPEATED_LINE = 5
_TEXT_LIMIT = 300
_DETAIL_LIMIT = 80


def _window(text: str) -> str:
    """Признак лимита -> категория окна по тексту вокруг первого вхождения."""
    low = text.lower()
    for marker in LIMIT_MARKERS:
        idx = low.find(marker)
        if idx < 0:
            continue
        context = low[max(0, idx - 120): idx + len(marker) + 120]
        if _HINT_5H.search(context):
            return "limit_5h"
        if _HINT_WEEK.search(context):
            return "limit_week"
        if _HINT_MONTH.search(context):
            return "limit_month"
        return "limit_unknown"
    return ""


def _parse_datetime(raw: str) -> datetime | None:
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _epoch(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        parsed = _parse_datetime(value)
        return parsed.timestamp() if parsed else None
    return None


def _until(text: str, base: float | None) -> str | None:
    """ISO-срок из текста: абсолютная дата-время или относительные N минут/часов/дней."""
    absolute = _UNTIL_ABS.search(text)
    if absolute:
        parsed = _parse_datetime(absolute.group(1))
        if parsed is not None:
            return parsed.isoformat()
    relative = _UNTIL_REL.search(text)
    if relative and base is not None:
        try:
            amount = int(relative.group(1))
            unit = relative.group(2).lower()
            seconds = amount * {"minute": 60, "hour": 3600, "day": 86400}[unit.rstrip("s")]
            return (datetime.fromtimestamp(base) + timedelta(seconds=seconds)).isoformat()
        except (OverflowError, ValueError, OSError):
            return None  # непредставимый срок неизвестен, категория лимита сохраняется
    return None


def _limit(source: dict[str, tuple[str, float]], finished_at: object) -> tuple[str, str | None]:
    """Первый файл с признаком лимита -> (категория, until). Файлы в порядке brief."""
    for text, mtime in source.values():
        category = _window(text)
        if not category:
            continue
        base = _epoch(finished_at)
        return category, _until(text, base if base is not None else mtime)
    return "", None


def _repeats(answer: str) -> bool:
    """Одна и та же непустая строка 5 и более раз подряд."""
    streak, prev = 0, None
    for line in answer.splitlines():
        stripped = line.strip()
        if not stripped:
            prev = None
            streak = 0
            continue
        streak = streak + 1 if stripped == prev else 1
        prev = stripped
        if streak >= _REPEATED_LINE:
            return True
    return False


def classify(job: str) -> dict:
    """Ровно одна категория для задания; порядок: cancelled, launch_error, limit, degraded, ok.
    Каталог задания открывается по fd (O_DIRECTORY|O_NOFOLLOW): каталог-симлинк
    наружу — отказ, файлы за ним не читаются."""
    try:
        with view.opened_job(job) as dir_fd:
            return _classify_dir_fd(dir_fd, job)
    except (OSError, view.ViewError):
        return _outcome({}, {}, "launch_error", "no_result")


def _classify_dir_fd(dir_fd: int, job: str) -> dict:
    result = view._read_json_at(dir_fd, "result.json")
    status = view._read_json_at(dir_fd, "status.json")
    state = status.get("state")
    res_status = result.get("status")
    rc = result.get("rc", status.get("rc"))
    reason = result.get("reason")
    if reason == "cancelled" or res_status == "cancelled" or state == "cancelled":
        return _outcome(result, status, "cancelled", "cancelled")

    if isinstance(reason, str) or reason is None:
        reason_text = reason if isinstance(reason, str) else ""
    else:
        reason_text = json.dumps(reason, ensure_ascii=False)

    # launch_error: result.json отсутствует, симлинк или не читается
    try:
        info = os.stat("result.json", dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        info = None
    if not result and (state != "done" or info is not None):
        return _outcome(result, status, "launch_error", "no_result")
    if reason == "runner_gone":
        return _outcome(result, status, "launch_error", "runner_gone")
    if reason == "launch_error":  # C8: формат _launch_failed из hw_run.py
        return _outcome(result, status, "launch_error", "launch_error")
    if res_status == "refused":
        return _outcome(result, status, "launch_error", "refused")
    if rc == 2:
        return _outcome(result, status, "launch_error", "rc_2")
    if reason == "self_reported_partial":
        # hw-run: статус partial — работа есть, исполнитель сам сообщил о частичности;
        # деградация с явной причиной partial (не текстом reason)
        return _outcome(result, status, "degraded", "partial")

    # limit_*: reason, stderr_tail, stderr.txt, answer — в этом порядке
    sources: dict[str, tuple[str, float]] = {}
    for name in ("reason", "stderr_tail", "answer"):
        value = result.get(name)
        if isinstance(value, str):
            sources[name] = (view.redact(value), _mtime(dir_fd, "result.json"))
    try:
        sources["stderr.txt"] = (view.redact(view.read_untrusted_at(dir_fd, "stderr.txt")),
                                 _mtime(dir_fd, "stderr.txt"))
    except OSError:
        pass
    if reason == "rate_limited":
        # hw-run: предел частоты запросов (не окно квоты) — повтор после паузы; строка причины
        # содержит «rate_limit», поэтому до поиска признаков лимита дело не доходит.
        return _outcome(result, status, "degraded", "rate_limited")
    # limit_* по тексту — только если не здоровый ok (отчёты ревью часто содержат «лимит»)
    skip_limit_scan = (
        res_status == "ok"
        and rc == 0
        and result.get("complete") is not False
    )
    if not skip_limit_scan:
        category, until = _limit(sources, result.get("finished_at", status.get("finished_at")))
        if category:
            return _outcome(result, status, category, None, until)
    if reason == "limit":  # метка лимита из hw_run.py (LIMIT_RE): окна в тексте нет
        return _outcome(result, status, "limit_unknown", None, None)

    # degraded
    answer = result.get("answer") if isinstance(result.get("answer"), str) else ""
    proof = result.get("runtime_proof")
    proof = proof if isinstance(proof, dict) else {}
    if res_status == "ok":
        if not answer.strip():
            return _outcome(result, status, "degraded", "empty")
    if result.get("complete") is False:
        return _outcome(result, status, "degraded", "truncated")
    if _repeats(answer):
        return _outcome(result, status, "degraded", "repeats")
    if result.get("effort_match") is False:
        return _outcome(result, status, "degraded", "effort_mismatch")
    if proof.get("model_match") is False:
        return _outcome(result, status, "degraded", "model_mismatch")
    if res_status == "failed" and not reason_text.strip():
        return _outcome(result, status, "degraded", "refusal_without_reason")
    # C8: status != ok с непустым reason — служебная метка обвязки, не вердикт задачи
    if res_status != "ok" and reason_text.strip():
        return _outcome(result, status, "degraded", view.redact(reason_text)[:_DETAIL_LIMIT])

    # fail-closed: ok только по доказанному успеху, иначе degraded с меткой правила
    if res_status != "ok":
        return _outcome(result, status, "degraded", "not_ok_status")
    if type(rc) is not int or rc != 0:
        return _outcome(result, status, "degraded", "rc_not_zero")
    if state != "done":
        return _outcome(result, status, "degraded", "not_done")
    if result.get("survivors_unverified") is True or status.get("survivors_unverified") is True:
        return _outcome(result, status, "degraded", "survivors_unverified")
    if result.get("job_id") != job:
        return _outcome(result, status, "degraded", "job_id_mismatch")
    return _outcome(result, status, "ok", None)


def _mtime(dir_fd: int, name: str) -> float:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mtime
    except OSError:
        return 0.0


def _outcome(result: dict, status: dict, category: str,
             detail: str | None = None, until: str | None = None) -> dict:
    return {
        "job_id": result.get("job_id") if isinstance(result.get("job_id"), str) else None,
        "category": category,
        "detail": detail,
        "until": until,
        "rc": result.get("rc", status.get("rc")),
        "status": result.get("status", status.get("state")),
        "agent": result.get("agent") if isinstance(result.get("agent"), str) else None,
    }


# --- CLI ------------------------------------------------------------------------


def _short(value: object) -> object:
    if isinstance(value, str):
        return str(view.redact(value))[:_TEXT_LIMIT]
    return value


def build_parser() -> "view._QuietParser":
    parser = view._QuietParser(description="Категория исхода задания hw-run")
    sub = parser.add_subparsers(dest="cmd", required=True)
    classify_cmd = sub.add_parser("classify")
    classify_cmd.add_argument("job")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        job = view.check_job_id(args.job)
    except view.ViewError as error:
        view._print({"error": str(error)})
        return 2
    outcome = classify(job)
    outcome["job_id"] = job
    view._print({key: _short(value) for key, value in outcome.items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
