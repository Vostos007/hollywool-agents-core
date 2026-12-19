#!/usr/bin/env python3
"""gbrain_maintain — недельная встроенная уборка gbrain как дело реестра (#197).

Запускает в контейнере gbrain безопасную уборку (`gbrain maintain --safe --json`:
без удалений страниц и без вызовов моделей, платные «сны» (dream) не включаются),
проверяет ответ и складывает краткий отчёт в
$XDG_STATE_HOME/hw-run/gbrain-maintain/last.json; прежний last.json становится
prev.json. Других файлов нет, полный ответ (~1 МБ) не сохраняется.

Проверки (любое нарушение — код 1 и одна строка причины в stderr):
- команда отработала с кодом 0 и уложилась в таймаут (по умолчанию 1500 с);
- stdout разбирается как JSON-объект;
- page_count в before/after.health — целые, после уборки страниц не меньше,
  чем до (ни одной страницы не удалено);
- ни одно действие не отчиталось статусом с «fail»/«error».

На успех печатается одна строка итога в stdout. Префикс команды подменяется
флагом --cmd (тестовая подстановка), таймаут — флагом --timeout-s; к префиксу
всегда добавляются аргументы `maintain --safe --json`. Только stdlib.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CMD = "sudo -n docker exec gbrain /app/bin/gbrain"
MAINTAIN_ARGS = ("maintain", "--safe", "--json")
DEFAULT_TIMEOUT_S = 1500.0
FAIL_MARKERS = ("fail", "error")
STDERR_SNIPPET = 200


class MaintainError(Exception):
    """Нарушение контракта уборки: одна строка причины, код 1."""


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") \
        or Path(os.environ.get("HOME") or str(Path.home())) / ".local" / "state"
    return Path(base) / "hw-run" / "gbrain-maintain"


def flatten(text: str, limit: int) -> str:
    """Чужой многострочный вывод в одну строку с обрезкой."""
    return " ".join((text or "").split())[:limit]


def run_maintain(prefix: str, timeout_s: float) -> subprocess.CompletedProcess:
    argv = shlex.split(prefix) + list(MAINTAIN_ARGS)
    try:
        return subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        raise MaintainError(
            f"таймаут {timeout_s:g} с: убит только локальный вызов; "
            f"процесс в контейнере мог продолжиться") from None
    except OSError as exc:
        raise MaintainError(f"команда не запускается: {exc}") from None


def page_count(payload: dict, side: str) -> int:
    node = payload.get(side)
    if not isinstance(node, dict):
        raise MaintainError(f"в ответе нет объекта {side}")
    health = node.get("health")
    if not isinstance(health, dict):
        raise MaintainError(f"в {side} нет объекта health")
    value = health.get("page_count")
    if isinstance(value, bool) or not isinstance(value, int):
        raise MaintainError(f"{side}.health.page_count — не целое число: {value!r}")
    return value


def short_actions(payload: dict) -> list[dict]:
    raw = payload.get("actions")
    if not isinstance(raw, list):
        raise MaintainError("в ответе нет списка actions")
    short = []
    for index, action in enumerate(raw):
        if not isinstance(action, dict):
            raise MaintainError(f"действие #{index} — не объект")
        status = action.get("status")
        if not isinstance(status, str) or not status.strip():
            raise MaintainError(f"действие #{index} ({action.get('name')!r}) без статуса")
        lowered = status.lower()
        if any(marker in lowered for marker in FAIL_MARKERS):
            raise MaintainError(f"действие {action.get('name') or index}: статус {status!r}")
        name, message = action.get("name"), action.get("message")
        short.append({
            "name": name if isinstance(name, str) else "",
            "status": status,
            "message": message if isinstance(message, str) else "",
        })
    return short


def validate_and_summarize(raw_output: str) -> tuple[dict, dict]:
    try:
        payload = json.loads(raw_output)
    except ValueError as exc:
        head = flatten(raw_output, 120)
        raise MaintainError(
            f"вывод не разбирается как JSON ({type(exc).__name__}): {head!r}") from None
    if not isinstance(payload, dict):
        raise MaintainError(f"JSON — не объект, а {type(payload).__name__}")
    if payload.get("mode") != "safe":  # запуск всегда --safe: иной режим в ответе — не наш
        raise MaintainError(f"режим ответа {payload.get('mode')!r} вместо 'safe'")
    before = page_count(payload, "before")
    after = page_count(payload, "after")
    if after < before:
        raise MaintainError(f"page_count уменьшился: {before} → {after} (страницы удалены)")
    actions = short_actions(payload)
    before_health = payload["before"]["health"]
    after_health = payload["after"]["health"]
    report = {
        "mode": payload.get("mode"),
        "page_count": {"before": before, "after": after},
        "stale_pages": {"before": before_health.get("stale_pages"),
                        "after": after_health.get("stale_pages")},
        "missing_embeddings": after_health.get("missing_embeddings"),
        "actions": actions,
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    return report, payload


def write_report(report: dict) -> Path:
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    last = folder / "last.json"
    if last.exists():
        os.replace(last, folder / "prev.json")
    tmp = folder / "last.json.tmp"
    payload = (json.dumps(report, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    os.replace(tmp, last)
    return last


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Недельная безопасная уборка gbrain: проверка ответа и краткий отчёт.")
    parser.add_argument("--cmd", default=DEFAULT_CMD,
                        help="префикс команды (по умолчанию «sudo -n docker exec gbrain /app/bin/gbrain»); "
                             "к нему добавляются «maintain --safe --json»")
    parser.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S,
                        help=f"таймаут команды в секундах (по умолчанию {DEFAULT_TIMEOUT_S:g})")
    args = parser.parse_args(argv)
    if not args.timeout_s > 0:
        print("gbrain-maintain: --timeout-s должен быть положительным числом секунд",
              file=sys.stderr)
        return 1
    try:
        proc = run_maintain(args.cmd, args.timeout_s)
        if proc.returncode != 0:
            snippet = flatten(proc.stderr, STDERR_SNIPPET)
            detail = f", stderr: {snippet!r}" if snippet else " (stderr пуст)"
            raise MaintainError(f"код команды {proc.returncode}{detail}")
        report, payload = validate_and_summarize(proc.stdout)
        path = write_report(report)
    except MaintainError as exc:
        print(f"gbrain-maintain: {exc}", file=sys.stderr)
        return 1
    print(
        f"gbrain-maintain: OK mode={report['mode']} "
        f"page_count {report['page_count']['before']}→{report['page_count']['after']} "
        f"stale_pages {report['stale_pages']['before']}→{report['stale_pages']['after']} "
        f"missing_embeddings={payload['after']['health'].get('missing_embeddings')} "
        f"actions={len(report['actions'])} отчёт: {path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
