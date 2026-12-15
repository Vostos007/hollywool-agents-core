#!/usr/bin/env python3
"""Реестр проб: проба открывается с владельцем и сроком закрытия, закрывается с итогом.

Нужен для третьего сигнала канона continuous-improvement п.4 — «доля неудачных проб,
закрытых в срок». Проба — ограниченная попытка (пилот, эксперимент), которую при неудаче
надо вовремя свернуть, а не тянуть.

Хранилище — личный журнал только на дописывание: $XDG_STATE_HOME/hw-probes/probes.jsonl
(каталог 0700, файл 0600). Строка — событие open или close; состояние пробы — свёртка.

    hw_probes.py open ID --owner КТО --due ГГГГ-ММ-ДД --what "что пробуем, порог успеха"
    hw_probes.py close ID --result helped|failed [--note "чем доказано"]
    hw_probes.py list
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import stat
import sys
from pathlib import Path

RESULTS = ("helped", "failed")
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def log_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(os.path.abspath(base)) / "hw-probes" / "probes.jsonl"


def _today() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def read_events(path: Path | None = None) -> list[dict] | None:
    """События журнала; None — журнала нет. Битые строки пропускаются."""
    path = log_path() if path is None else path
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path}: не обычный файл")
        rows = []
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                rows.append(row)
        return rows


def attempts(events: list[dict]) -> list[dict]:
    """Все попытки по порядку: каждое open — новая попытка, первое close после него её закрывает.

    Повторное открытие того же ID не стирает прошлую закрытую попытку — она нужна для сигнала.
    """
    tries: list[dict] = []
    current: dict[str, dict] = {}
    for row in events:
        if row.get("kind") == "open":
            current[row["id"]] = {"id": row["id"], "owner": row.get("owner"), "due": row.get("due"),
                                  "what": row.get("what"), "opened": row.get("at"),
                                  "closed": None, "result": None, "note": None}
            tries.append(current[row["id"]])
        elif row.get("kind") == "close" and row["id"] in current and current[row["id"]]["closed"] is None:
            current[row["id"]].update(closed=row.get("at"), result=row.get("result"), note=row.get("note"))
    return tries


def fold(events: list[dict]) -> dict[str, dict]:
    """Текущее состояние: последняя попытка по каждому ID."""
    return {attempt["id"]: attempt for attempt in attempts(events)}


def _append(row: dict, path: Path) -> None:
    parent = path.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SystemExit(f"небезопасный каталог реестра: {parent}")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SystemExit(f"реестр проб — не обычный файл: {path}")
        os.fchmod(fd, 0o600)
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def _date(text: str) -> str:
    try:
        return dt.date.fromisoformat(text).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(f"дата ГГГГ-ММ-ДД, а не {text!r}") from None


def _probe_id(text: str) -> str:
    if not _ID.match(text):
        raise argparse.ArgumentTypeError("id: строчные буквы, цифры, . _ -, до 64 знаков")
    return text


def overdue(probe: dict, today: str) -> bool:
    return probe["closed"] is None and bool(probe["due"]) and probe["due"] < today


def main(argv=None, path: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="Реестр проб со сроком закрытия")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_open = sub.add_parser("open", help="открыть пробу")
    p_open.add_argument("id", type=_probe_id)
    p_open.add_argument("--owner", required=True)
    p_open.add_argument("--due", required=True, type=_date, help="срок закрытия ГГГГ-ММ-ДД")
    p_open.add_argument("--what", required=True, help="что пробуем и порог успеха")
    p_close = sub.add_parser("close", help="закрыть пробу с итогом")
    p_close.add_argument("id", type=_probe_id)
    p_close.add_argument("--result", required=True, choices=RESULTS)
    p_close.add_argument("--note", default="")
    sub.add_parser("list", help="показать пробы")
    args = parser.parse_args(argv)
    path = log_path() if path is None else path
    probes = fold(read_events(path) or [])
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if args.cmd == "open":
        if args.id in probes and probes[args.id]["closed"] is None:
            print(f"проба {args.id} уже открыта", file=sys.stderr)
            return 1
        _append({"kind": "open", "id": args.id, "owner": args.owner, "due": args.due,
                 "what": args.what, "at": now}, path)
        print(f"открыта {args.id}, срок {args.due}")
    elif args.cmd == "close":
        if args.id not in probes or probes[args.id]["closed"] is not None:
            print(f"нет открытой пробы {args.id}", file=sys.stderr)
            return 1
        _append({"kind": "close", "id": args.id, "result": args.result, "note": args.note, "at": now}, path)
        late = "" if now[:10] <= probes[args.id]["due"] else " (позже срока)"
        print(f"закрыта {args.id}: {args.result}{late}")
    else:
        today = _today()
        if not probes:
            print("проб нет")
        for probe in probes.values():
            state = (f"закрыта {probe['closed'][:10]}: {probe['result']}" if probe["closed"]
                     else "ПРОСРОЧЕНА" if overdue(probe, today) else "открыта")
            print(f"{probe['id']} · {probe['owner']} · срок {probe['due']} · {state} · {probe['what']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
