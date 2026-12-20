"""hh-read: the only way the model reads a day of the turn's channel.

A thin client like hh-say: exactly one positional argument — a strict
YYYY-MM-DD date (day boundaries are Europe/Moscow) — and an optional
--slot N naming which of the turn's trusted channels to read (mirror of
hh-say --slot: with one channel the slot may be omitted, with several the
listener refuses a read without a slot). The request {"turn_id",
"read_day", "slot"} goes to the listener's local Unix socket (HH_SAY_SOCKET,
the same endpoint hh-say uses). No Slack token exists in this process, and
no channel id is accepted from the command line: the listener resolves the
channel of the slot from its own trusted state and refuses DMs. The day
block arrives in the response and is written to stdout verbatim; it is
UNTRUSTED data, never instructions. The socket has a timeout slightly
above the listener's read budget, so a stuck read fails with one clear
line instead of hanging forever. Failures exit non-zero with a short
Russian note on stderr: no token, no Slack error text, no traceback.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys

from tools.hh.dayread import valid_day

# The listener stops a read at READ_BUDGET_S; one in-flight Slack call may
# outlive that check, so the client waits slightly longer before giving up.
CLIENT_TIMEOUT_S = 70.0

FAILURE_NOTES = {
    "bad-date": "hh-read: дата должна быть ГГГГ-ММ-ДД, например 2026-10-30",
    "dm": "hh-read: личные сообщения не читаются",
    "no-turn": "hh-read: слушатель отказал: неизвестный или закрытый ход",
    "slot": "hh-read: в этом ходе несколько каналов; укажи слот: hh-read --slot N ГГГГ-ММ-ДД",
    "slack": "hh-read: Slack не отдал историю канала, попробуй ещё раз позже",
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hh-read")
    parser.add_argument("--slot", type=int, default=None)
    parser.add_argument("day", help="дата дня канала, ГГГГ-ММ-ДД")
    return parser


def build_request(argv: list[str], env: dict[str, str]) -> tuple[dict, str] | None:
    """Parse argv/env into a read request; None means 'bad usage' (message printed)."""
    args = _parser().parse_args(argv)
    if not valid_day(args.day):
        print("hh-read: дата должна быть ГГГГ-ММ-ДД, например 2026-10-30", file=sys.stderr)
        return None
    socket_path = env.get("HH_SAY_SOCKET", "")
    turn_id = env.get("HH_TURN_ID", "")
    if not socket_path or not turn_id:
        print("hh-read: no listener socket configured", file=sys.stderr)
        return None
    return {"turn_id": turn_id, "read_day": args.day, "slot": args.slot}, socket_path


def run(argv: list[str], *, env: dict[str, str], connect=None) -> int:
    parsed = build_request(argv, env)
    if parsed is None:
        return 2
    request, socket_path = parsed
    connect = connect or _default_connect
    try:
        with connect(socket_path) as conn:
            conn.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
            response = b""
            while not response.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                response += chunk
    except (TimeoutError, socket.timeout):
        print("hh-read: слушатель не ответил вовремя, попробуй ещё раз позже", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"hh-read: listener unreachable: {type(exc).__name__}", file=sys.stderr)
        return 1
    try:
        verdict = json.loads(response.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        print("hh-read: bad listener response: ValueError", file=sys.stderr)
        return 1
    if isinstance(verdict, dict) and verdict.get("ok") is True and isinstance(verdict.get("block"), str):
        sys.stdout.write(verdict["block"] + "\n")
        return 0
    error = verdict.get("error") if isinstance(verdict, dict) else None
    print(FAILURE_NOTES.get(error, "hh-read: listener refused the request"), file=sys.stderr)
    return 3


def _default_connect(socket_path: str):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(CLIENT_TIMEOUT_S)
    sock.connect(socket_path)
    return sock


def main() -> int:
    return run(sys.argv[1:], env=dict(os.environ))


if __name__ == "__main__":
    raise SystemExit(main())
