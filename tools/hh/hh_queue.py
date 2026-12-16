"""hh-queue: the owner's watch queue, read-only, without a Slack token.

    hh-queue                 open items, oldest first, one line each
    hh-queue --since 2026-11-26T00:00   only items created since (ISO, MSK if naive)
    hh-queue --since 6h      ... or a relative age (m/h/d)
    hh-queue --json          JSON list (channel, ts, who, summary, permalink, route, urgency, created_at)

The database is opened with sqlite's `mode=ro`: this tool never writes,
never creates tables, and needs only read access to state.db.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

MSK = datetime.timezone(datetime.timedelta(hours=3))
DEFAULT_DB = Path.home() / ".local" / "state" / "hh" / "state.db"
COLUMNS = ("channel", "ts", "who", "summary", "permalink", "route", "urgency", "created_at")


def parse_since(value: str, *, now: float) -> float | None:
    match = re.fullmatch(r"(\d+)([mhd])", value.strip())
    if match:
        return now - int(match.group(1)) * {"m": 60, "h": 3600, "d": 86400}[match.group(2)]
    try:
        moment = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=MSK)
    return moment.timestamp()


def read_items(db: Path, *, since: float | None = None) -> list[dict]:
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'watch_queue'").fetchone()
        if not exists:
            return []
        query = f"SELECT {', '.join(COLUMNS)} FROM watch_queue WHERE state = 'open'"
        params: list = []
        if since is not None:
            query += " AND created_at >= ?"
            params.append(since)
        rows = conn.execute(query + " ORDER BY created_at, channel, ts", params).fetchall()
    finally:
        conn.close()
    return [dict(zip(COLUMNS, row)) for row in rows]


def render(item: dict) -> str:
    when = datetime.datetime.fromtimestamp(item["created_at"], MSK).strftime("%Y-%m-%d %H:%M")
    return (f"{when} [{item['urgency']}/{item['route']}] {item['channel']} {item['who']}: "
            f"{item['summary']} {item['permalink']}")


def main(argv: list[str] | None = None, *, out=sys.stdout, now: float | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hh-queue", description="Очередь наблюдения H_H (только чтение)")
    parser.add_argument("--since", default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--db", default=os.environ.get("HH_STATE_DB") or str(DEFAULT_DB))
    args = parser.parse_args(argv)
    since = None
    if args.since is not None:
        since = parse_since(args.since, now=time.time() if now is None else now)
        if since is None:
            print("hh-queue: --since ждёт ISO-дату или 30m/6h/2d", file=sys.stderr)
            return 2
    try:
        items = read_items(Path(args.db), since=since)
    except sqlite3.Error as exc:
        print(f"hh-queue: state.db недоступна ({type(exc).__name__})", file=sys.stderr)
        return 1
    if args.json:
        json.dump(items, out, ensure_ascii=False)
        out.write("\n")
    else:
        for item in items:
            out.write(render(item) + "\n")
    return 0
