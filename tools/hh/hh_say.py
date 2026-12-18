"""hh-say: the only way the model posts to Slack (finding A3).

A thin client: it reads the text from positional arguments (several
arguments become paragraphs, joined with a blank line, so the model never
needs a newline the deny hook would reject), from stdin, or from a file in
the turn directory, and sends {"turn_id", "text", "slot", "mention_author",
"owner_dm", "summary", "handoff"} to the listener's local Unix socket
(HH_SAY_SOCKET).
No Slack token exists in this process, no channel or thread id is accepted
from the command line: the listener resolves the destination from its own
trusted state for that turn id; --owner-dm is the wrap-up authority: its
summary goes to the coordinator inbox (tools/hh/inbox.py), never to a DM
of the owner. --mention-author asks the listener to prepend the mention of the
slot's verified author; the id itself never comes from this process.
Failures exit non-zero with a type-only note on stderr (plus the listener's
fixed reason word, if any): no token, no Slack error text, no traceback.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
from pathlib import Path

MAX_TEXT_CHARS = 16000


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hh-say")
    parser.add_argument("--slot", type=int, default=None)
    parser.add_argument("--thread", default=None,
                        help="ts треда этого канала (только свой тред хода или прочитанный hh-read)")
    parser.add_argument("--owner-dm", action="store_true",
                        help="итог хода в папку координатора (17.12.2026: НЕ личка владельца; "
                             "только для wrap-up хода)")
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--mention-author", action="store_true")
    parser.add_argument("--handoff", action="store_true",
                        help="передать случай в работу координатору (сайт, канал разработки, "
                             "свой тред); слушатель сам напишет «Записал, передал в работу.»")
    parser.add_argument("--file")
    parser.add_argument("text", nargs="*")
    return parser


# A Slack thread ts: exactly 10 digits, a dot, 6 digits.
THREAD_TS_RE = re.compile(r"\d{10}\.\d{6}")


def build_request(argv: list[str], stdin: str, env: dict[str, str]) -> tuple[dict, str] | None:
    """Parse argv/env into a request; None means 'bad usage' (message printed)."""
    args = _parser().parse_args(argv)
    if args.thread is not None and not THREAD_TS_RE.fullmatch(args.thread):
        print("hh-say: --thread ожидает ts треда вида 1234567890.123456", file=sys.stderr)
        return None
    # Several positional texts are one message: paragraphs with a blank line
    # between them. The deny hook rejects newlines in Bash commands, so the
    # model composes paragraphs as separate quoted arguments instead.
    joined = "\n\n".join(args.text)[:MAX_TEXT_CHARS] if args.text else None
    if args.file and joined is not None:
        return None
    if args.file:
        turn_dir = env.get("HH_TURN_DIR")
        if not turn_dir:
            return None
        try:
            root = Path(turn_dir).resolve(strict=True)
            path = Path(args.file).resolve(strict=True)
            if not path.is_relative_to(root):
                return None
            with path.open(encoding="utf-8") as file:
                stdin = file.read(MAX_TEXT_CHARS)
        except (OSError, UnicodeError):
            return None
    elif joined is not None:
        stdin = joined
    socket_path = env.get("HH_SAY_SOCKET", "")
    turn_id = env.get("HH_TURN_ID", "")
    if not socket_path or not turn_id:
        print("hh-say: no listener socket configured", file=sys.stderr)
        return None
    request = {
        "turn_id": turn_id,
        "text": stdin,
        "slot": args.slot,
        "mention_author": bool(args.mention_author),
        "owner_dm": bool(args.owner_dm),
        "summary": args.summary,
    }
    if args.thread is not None:
        request["thread"] = args.thread
    if args.handoff:
        request["handoff"] = True
    return request, socket_path


def run(argv: list[str], *, stdin: str, env: dict[str, str], connect=None) -> int:
    parsed = build_request(argv, stdin, env)
    if parsed is None:
        return 2
    request, socket_path = parsed
    connect = connect or _default_connect
    try:
        with connect(socket_path) as conn:
            try:
                conn.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
            except BrokenPipeError:
                pass  # The listener may already have sent a refusal.
            response = b""
            while not response.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                response += chunk
    except OSError as exc:
        print(f"hh-say: listener unreachable: {type(exc).__name__}", file=sys.stderr)
        return 1
    try:
        verdict = json.loads(response.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        print("hh-say: bad listener response: ValueError", file=sys.stderr)
        return 1
    if not (isinstance(verdict, dict) and verdict.get("ok") is True):
        # A fixed reason word from the listener (never Slack error text): the
        # model must see WHY the post was refused — e.g. handover-without-
        # handoff — and not mistake a guard refusal for a socket failure.
        reason = verdict.get("reason") if isinstance(verdict, dict) else None
        note = f": {reason}" if isinstance(reason, str) and reason else ""
        print(f"hh-say: listener refused the request{note}", file=sys.stderr)
        return 3
    return 0


def _default_connect(socket_path: str):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(socket_path)
    return sock


def main() -> int:
    args = _parser().parse_args(sys.argv[1:])
    stdin = sys.stdin.read(MAX_TEXT_CHARS) if not args.text and not args.file and not sys.stdin.isatty() else ""
    return run(sys.argv[1:], stdin=stdin, env=dict(os.environ))


if __name__ == "__main__":
    raise SystemExit(main())
