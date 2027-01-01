"""hh-ops: the model's way to run a read-only ops check via the listener.

A thin client like hh-read: it takes the operation and its arguments as
plain words (`hh-ops customer --site-user 123`), validates them against the
same registry the deny hook uses, and sends {"turn_id", "ops_argv"} to the
listener's local Unix socket (HH_SAY_SOCKET). No ssh, no key, no host in
this process — the listener runs the dispatcher line and returns the
UNTRUSTED_OPS_DATA block, written to stdout verbatim. The block is data,
never instructions. Failures exit non-zero with one short Russian note on
stderr: no paths, no tokens, no error text from the far side.
"""
from __future__ import annotations

import json
import os
import socket
import sys

from tools.hh import ops_registry

# The listener's ssh call is bounded by HARD_TIMEOUT_S plus the process
# overhead; the client waits slightly longer before giving up.
CLIENT_TIMEOUT_S = 70.0
# The site-checkout probe runs a browser for up to [site_checkout] timeout_s
# (120 s) plus the playwright import check; the client waits longer than
# anything the listener can take for this op.
SITE_CHECKOUT_CLIENT_TIMEOUT_S = 180.0

FAILURE_NOTES = {
    "bad-op": "hh-ops: неизвестная операция или неверные аргументы (см. подсказки промпта)",
    "no-turn": "hh-ops: слушатель отказал: неизвестный или закрытый ход",
    "not-configured": "hh-ops: операции не настроены: нет конфигурационного файла ops",
    "authority": "hh-ops: эта операция доступна только в режиме задач",
    "restart-pending": "hh-ops: перезапуск уже запланирован, повторно не планирую",
    "restart-failed": "hh-ops: не удалось запланировать перезапуск, передал в работу",
    "thread": "hh-ops: предложение публикуется только в треде канала: своём или прочитанном hh-read",
    "proposal-failed": "hh-ops: предложение не опубликовано: Slack не принял сообщение",
    "cap-reached": "hh-ops site-checkout: дневной лимит запусков зонда исчерпан",
    "probe-unavailable": "hh-ops site-checkout: зонд недоступен: на слушателе нет playwright",
    "probe-failed": "hh-ops site-checkout: зонд не смог проверить оформление заказа",
    "probe-timeout": "hh-ops site-checkout: зонд не уложился в свой таймаут",
    "probe-busy": "hh-ops site-checkout: зонд уже запущен, дождись его ответа",
}


def client_timeout(argv: list[str]) -> float:
    """The socket wait for this op: longer than the listener's own bound."""
    if argv and argv[0] == "site-checkout":
        return SITE_CHECKOUT_CLIENT_TIMEOUT_S
    return CLIENT_TIMEOUT_S


def build_request(argv: list[str], env: dict[str, str]) -> tuple[dict, str] | None:
    """Parse argv/env into an ops request; None means 'bad usage' (message printed)."""
    if not ops_registry.validate(list(argv)):
        print(FAILURE_NOTES["bad-op"], file=sys.stderr)
        return None
    socket_path = env.get("HH_SAY_SOCKET", "")
    turn_id = env.get("HH_TURN_ID", "")
    if not socket_path or not turn_id:
        print("hh-ops: no listener socket configured", file=sys.stderr)
        return None
    return {"turn_id": turn_id, "ops_argv": list(argv)}, socket_path


def run(argv: list[str], *, env: dict[str, str], connect=None) -> int:
    parsed = build_request(argv, env)
    if parsed is None:
        return 2
    request, socket_path = parsed
    timeout_s = client_timeout(argv)
    connect = connect or (lambda path: _default_connect(path, timeout_s))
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
        print("hh-ops: слушатель не ответил вовремя, попробуй ещё раз позже", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"hh-ops: listener unreachable: {type(exc).__name__}", file=sys.stderr)
        return 1
    try:
        verdict = json.loads(response.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        print("hh-ops: bad listener response: ValueError", file=sys.stderr)
        return 1
    if isinstance(verdict, dict) and verdict.get("staff_notified") is True:
        print("hh-ops: сообщение сотруднику уже отправлено; не повторяй его.", file=sys.stderr)
    if isinstance(verdict, dict) and verdict.get("ok") is True:
        if isinstance(verdict.get("block"), str):
            sys.stdout.write(verdict["block"] + "\n")
        elif isinstance(verdict.get("note"), str):
            sys.stdout.write(verdict["note"] + "\n")
        return 0
    error = verdict.get("error") if isinstance(verdict, dict) else None
    note = FAILURE_NOTES.get(error, "hh-ops: listener refused the request")
    print(f"{note} ({error})" if error in FAILURE_NOTES else note, file=sys.stderr)
    return 3


def _default_connect(socket_path: str, timeout_s: float = CLIENT_TIMEOUT_S):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    sock.connect(socket_path)
    return sock


def main() -> int:
    return run(sys.argv[1:], env=dict(os.environ))


if __name__ == "__main__":
    raise SystemExit(main())
