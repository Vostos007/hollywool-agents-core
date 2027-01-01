"""Record the listener-failure notice in the coordinator inbox (systemd OnFailure).

Since the owner decision of 17.12.2026 the notice NEVER goes to a Slack DM:
the record goes to the coordinator inbox (tools/hh/inbox.py) — a gh issue
with label `hh:coordinator` when gh works, the durable fallback file
`<state_dir>/coordinator-inbox.jsonl` (0600) when it does not. The listener
drains the fallback file on its next ticks, so a dead listener is still
noticed even without gh.
"""
from __future__ import annotations

import re
import sys
import time
from pathlib import Path

from tools.hh import config
from tools.hh.audit import Audit
from tools.hh.inbox import Inbox

SEND_ERROR = "Не удалось отправить уведомление о сбое H_H."
UNIT_NAME = re.compile(r"hh-[A-Za-z0-9_.@-]{1,240}\.service")


def _gh():
    """The listener's gh runner (same credential, no second one); import late
    so a broken sayd import chain still leaves the fallback file working."""
    from tools.hh import sayd

    return sayd.GhRunner()


def inbox_sender(state_dir: Path | None = None):
    """The inbox factory for the standalone units (the watchdog shares it).

    HOME is resolved at CALL time: a systemd unit or a test may set it after
    the import.
    """

    def make() -> Inbox:
        root = state_dir or (Path.home() / ".local" / "state" / "hh")
        try:
            return Inbox(state_dir=root, audit=Audit(root), gh=_gh())
        except Exception:  # noqa: BLE001 - no gh: the fallback file still works
            return Inbox(state_dir=root, audit=Audit(root), gh=None)

    return make


def send_to_inbox(unit: str, *, state_dir: Path | None = None) -> None:
    box = inbox_sender(state_dir)()
    # The local date bounds the marker dedupe: the same unit crashing again
    # tomorrow is a NEW escalation, not a duplicate of the closed issue.
    # Each crash is its own event: the attempt time is the dedupe key, so a
    # second crash the same day pages again (the marker only prevents a
    # double issue for the SAME stored record).
    box.submit(f"failure:{unit}:{time.time_ns()}", "H_H: сбой слушателя",
               [f"бот H_H упал: {unit}"])


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or not UNIT_NAME.fullmatch(args[0]):
        print("Не указано имя службы H_H.", file=sys.stderr)
        return 2
    try:
        config.protect_listener()
        send_to_inbox(args[0])
    except (config.SecretError, OSError, ValueError, ImportError):
        print(SEND_ERROR, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
