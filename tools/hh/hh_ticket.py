"""hh-ticket: the model's way to turn a complaint thread into a GitHub issue.

A thin client like hh-ops: it takes the exact registry shape
(`hh-ticket create --slot N --repo OWNER/NAME`), validates it against the
same ticket registry the deny hook uses, and sends {"turn_id",
"ticket_argv"} to the listener's local Unix socket (HH_SAY_SOCKET). No gh
credential exists in this process, no title or body is ever accepted from
the command line: the listener builds the issue itself from the trusted
trigger record (fixed title pattern, class, permalink and the
`hh-ticket-key: <channel>/<thread_ts>` marker; no message text, no
author, no names/phones/emails), and the repository must be in the
`[work] repos` allowlist of routes.toml. The request stays id-only: the
listener resolves the thread from the turn's own trusted state.

Failures exit non-zero with one short Russian note on stderr: no paths, no
tokens, no error text from the far side.
"""
from __future__ import annotations

import json
import os
import socket
import sys

from tools.hh import ticket_registry

# gh plus the marker search/adopt round-trip must fit the listener-side
# budget; the client waits slightly longer before giving up.
CLIENT_TIMEOUT_S = 90.0

FAILURE_NOTES = {
    "bad-op": "hh-ticket: неизвестная команда или неверные аргументы (см. подсказки промпта)",
    "no-turn": "hh-ticket: слушатель отказал: неизвестный или закрытый ход",
    "thread": "hh-ticket: тред хода не найден в доверенном состоянии",
    "repo": "hh-ticket: репозиторий вне списка разрешённых (routes.toml, раздел work)",
    "provenance": "hh-ticket: нет записи о приёме сообщения (provenance) — тикет не создаётся",
    "exists": "hh-ticket: тикет для этого треда уже создан, второй не нужен",
    "failed": "hh-ticket: предыдущая попытка не удалась (см. причину в состоянии тикета)",
    "ambiguous": "hh-ticket: в репозитории уже две issue с этим маркером — создатель остановился",
    "gh": "hh-ticket: gh недоступен или ответил ошибкой, попробуй ещё раз позже",
}


def build_request(argv: list[str], env: dict[str, str]) -> tuple[dict, str] | None:
    """Parse argv/env into a ticket request; None means 'bad usage' (message printed)."""
    if not ticket_registry.validate(list(argv)):
        print(FAILURE_NOTES["bad-op"], file=sys.stderr)
        return None
    socket_path = env.get("HH_SAY_SOCKET", "")
    turn_id = env.get("HH_TURN_ID", "")
    if not socket_path or not turn_id:
        print("hh-ticket: no listener socket configured", file=sys.stderr)
        return None
    return {"turn_id": turn_id, "ticket_argv": list(argv)}, socket_path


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
        print("hh-ticket: слушатель не ответил вовремя, попробуй ещё раз позже", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"hh-ticket: listener unreachable: {type(exc).__name__}", file=sys.stderr)
        return 1
    try:
        verdict = json.loads(response.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        print("hh-ticket: bad listener response: ValueError", file=sys.stderr)
        return 1
    if isinstance(verdict, dict) and verdict.get("ok") is True:
        if isinstance(verdict.get("note"), str):
            sys.stdout.write(verdict["note"] + "\n")
        return 0
    error = verdict.get("error") if isinstance(verdict, dict) else None
    print(FAILURE_NOTES.get(error, "hh-ticket: listener refused the request"), file=sys.stderr)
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
