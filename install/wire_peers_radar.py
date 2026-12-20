#!/usr/bin/env python3
"""Opt-in reversible installer for hooks/peers_radar_hook.py across Claude Code, Codex, and AGY."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

MARKER = "hooks/peers_radar_hook.py"
CMD_TEMPLATE = (
    "sh -c 'f=\"$HOME/.config/hollywool-agents/home/hooks/peers_radar_hook.py\"; "
    "[ -f \"$f\" ] || exit 0; exec python3 -B \"$f\"'"
)
AGY_CMD_TEMPLATE = (
    "sh -c 'f=\"$HOME/.config/hollywool-agents/home/hooks/peers_radar_hook.py\"; "
    "[ -f \"$f\" ] || { printf \"{}\\n\"; exit 0; }; exec python3 -B \"$f\" --agy'"
)
OWN_COMMANDS = frozenset({CMD_TEMPLATE, AGY_CMD_TEMPLATE})


def _load_json(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _is_our_hook(h: object) -> bool:
    return isinstance(h, dict) and isinstance(h.get("command"), str) and h["command"] in OWN_COMMANDS


def wire_claude_or_codex(path: pathlib.Path, *, uninstall: bool = False) -> str:
    data = _load_json(path)
    hooks = data.setdefault("hooks", {})
    ups = hooks.setdefault("UserPromptSubmit", [])
    cleaned = []
    for entry in ups:
        if not isinstance(entry, dict):
            cleaned.append(entry)
            continue
        if _is_our_hook(entry):
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list):
            kept = [h for h in inner if not _is_our_hook(h)]
            if kept:
                cleaned.append({**entry, "hooks": kept})
        else:
            cleaned.append(entry)
    if not uninstall:
        cleaned.append({"hooks": [{"type": "command", "command": CMD_TEMPLATE, "timeout": 4}]})
    hooks["UserPromptSubmit"] = cleaned
    _save_json(path, data)
    return "removed" if uninstall else "wired"


def wire_agy(path: pathlib.Path, *, uninstall: bool = False) -> str:
    data = _load_json(path)
    key = "hollywool-peers-radar"
    if uninstall:
        data.pop(key, None)
    else:
        data[key] = {
            "PreInvocation": [
                {
                    "type": "command",
                    "command": AGY_CMD_TEMPLATE,
                    "timeout": 4,
                }
            ]
        }
    _save_json(path, data)
    return "removed" if uninstall else "wired"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Wire or unwire peers_radar_hook across Claude, Codex, and AGY.")
    ap.add_argument("--uninstall", action="store_true", help="Remove peers_radar_hook entries.")
    ap.add_argument("--home", default=str(pathlib.Path.home()), help="Target home directory.")
    args = ap.parse_args(argv)

    home = pathlib.Path(args.home)
    targets = [
        ("claude", home / ".claude/settings.json", wire_claude_or_codex),
        ("codex", home / ".codex/hooks.json", wire_claude_or_codex),
        ("agy", home / ".gemini/config/hooks.json", wire_agy),
    ]
    for name, path, fn in targets:
        if path.is_file() or not args.uninstall:
            status = fn(path, uninstall=args.uninstall)
            print(f"{name}: {status} ({path})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
