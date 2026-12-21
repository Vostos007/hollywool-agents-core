#!/usr/bin/env python3
"""Verify that every supported CLI invokes the canonical agent hooks — and that
the report names the REAL wiring for pi and OpenCode.

Наряд lanes-B (B4, аудит §1 правило 7, §6): прежний отчёт печатал «pi: no hook
mechanism» и «opencode: no Bash hook mechanism (shared = status plugin only)»,
хотя у pi есть реальный tool_call-сторож (orchestration/jev/pi_jev.ts зовёт
no_hidden_agents.py и резолвит ~/.agents/hooks/), а OpenCode-плагин только
маршрутизирует скиллы и сторожа bash-команд не имеет. Отчёт обязан называть
фактическую проводку каждого клиента; ненулевой код — когда заявленный сторож
или ссылка не находятся на диске.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HOOKS = ("no_hidden_agents.py",)
DEFAULTS = {
    "claude": Path.home() / ".claude/settings.json",
    "codex": Path.home() / ".codex/hooks.json",
}
PI_PLUGIN = REPO / "orchestration" / "jev" / "pi_jev.ts"
OPENCODE_PLUGIN = REPO / "orchestration" / "jev" / "opencode_jev.ts"


def _commands(path: Path) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [
        hook["command"]
        for entries in (data.get("hooks") or {}).values()
        if isinstance(entries, list)
        for entry in entries
        if isinstance(entry, dict)
        for hook in entry.get("hooks", [])
        if isinstance(hook, dict) and isinstance(hook.get("command"), str)
    ]


def _installed_guard() -> Path:
    return Path.home() / ".agents" / "hooks" / "no_hidden_agents.py"


def _pi_row() -> tuple[str, bool]:
    """(строка отчёта, проводка в порядке) для pi: сторож в tool_call плагина."""
    try:
        text = PI_PLUGIN.read_text(encoding="utf-8")
    except OSError:
        return "pi: no guard on disk (plugin file missing)", False
    if "no_hidden_agents.py" not in text or "tool_call" not in text:
        return "pi: no guard wired in plugin", False
    where = "~/.agents/hooks/" if _installed_guard().is_file() else "checkout hooks/"
    return f"pi: real guard wired via tool_call -> no_hidden_agents.py (resolves {where})", True


def _opencode_row() -> tuple[str, bool]:
    """(строка отчёта, проводка в порядке) для OpenCode: сторожа bash нет.

    Плагин только маршрутизирует скиллы (chat.message -> skill_route); API
    сторожа bash-команд плагин не использует — отчёт называет это честно.
    """
    try:
        text = OPENCODE_PLUGIN.read_text(encoding="utf-8")
    except OSError:
        return "opencode: plugin missing (no guard on disk)", False
    if "no_hidden_agents" in text:
        return "opencode: guard wired in plugin", True
    return "opencode: no guard (plugin routes skills only)", True


def report(paths: dict[str, Path] = DEFAULTS) -> int:
    failed = False
    for cli, path in paths.items():
        commands = _commands(path)
        ok = all(any(f".agents/hooks/{hook}" in command for command in commands) for hook in HOOKS)
        if ok:
            print(f"{cli}: wired via ~/.agents/hooks")
        else:
            print(f"{cli}: missing")
            failed = True
    pi_line, pi_ok = _pi_row()
    print(pi_line)
    failed |= not pi_ok
    opencode_line, _opencode_ok = _opencode_row()
    print(opencode_line)
    return int(failed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", action="store_true")
    parser.parse_args(argv)
    code = report()
    print(f"exit={code}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
