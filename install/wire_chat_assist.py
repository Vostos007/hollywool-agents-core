#!/usr/bin/env python3
"""install/wire_chat_assist.py — подключает prompt-enhancer («++») и chat-headsup
в нативные hooks.json Codex и Antigravity (AGY).

- Codex (`~/.codex/hooks.json`):
  - `UserPromptSubmit`: `prompt_enhancer_hook.py` (timeout 20) + `chat_headsup_hook.py` (`prompt`)
  - `PostToolUse`: `chat_headsup_hook.py` (`post_tool`)
  - `Stop`: `chat_headsup_hook.py` (`stop`)
- AGY (`~/.gemini/config/hooks.json`, группа `hollywool-chat-assist`):
  - `PreInvocation`: `prompt_enhancer_hook.py` (`HW_HOOK_FORMAT=antigravity`, timeout 20)
                     + `chat_headsup_hook.py` (`HW_HOOK_FORMAT=antigravity`, `pre_invocation`)
  - `Stop`: `chat_headsup_hook.py` (`HW_HOOK_FORMAT=antigravity`, `stop`)

Claude Code использует нативные моды (`prompt-enhancer` и `chat-headsup` из
`claude-mods`), поэтому `~/.claude/settings.json` не трогаем.
Идемпотентно; `--restore` снимает только записи этого установщика; `--home` для тестов.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import tempfile
from pathlib import Path

ENHANCER_REL = "hooks/prompt_enhancer_hook.py"
HEADSUP_REL = "hooks/chat_headsup_hook.py"


def _fail_open_cmd(rel_path: str, env_prefix: str = "", agy: bool = False) -> str:
    """Оборачивает вызов скрипта в fail-open обёртку (как install/register_hook.py):
    отсутствующий файл логируется в missing.log и завершается с rc=0, не ломая сессию."""
    prefix = f"{env_prefix} " if env_prefix else ""
    fallback = 'printf "%s\\n" "{}"; ' if agy else ""
    return (
        f"{prefix}sh -c 'f=\"$HOME/.config/hollywool-agents/home/$1\"; "
        "[ -f \"$f\" ] || { mkdir -p \"${HOME}/.cache/hollywool-hooks\" 2>/dev/null; "
        "printf \"%s %s\\n\" \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\" \"$f\" "
        ">> \"${HOME}/.cache/hollywool-hooks/missing.log\" 2>/dev/null; "
        f"{fallback}exit 0; }}; exec python3 \"$f\"' hw-hook '{rel_path}'"
    )


CODEX_HOOKS: dict[str, list[dict]] = {
    "UserPromptSubmit": [
        {"type": "command", "command": _fail_open_cmd(ENHANCER_REL), "timeout": 20},
        {"type": "command", "command": _fail_open_cmd(HEADSUP_REL, "HW_HEADSUP_EVENT=prompt"), "timeout": 5},
    ],
    "PostToolUse": [
        {"type": "command", "command": _fail_open_cmd(HEADSUP_REL, "HW_HEADSUP_EVENT=post_tool"), "timeout": 5},
    ],
    "Stop": [
        {"type": "command", "command": _fail_open_cmd(HEADSUP_REL, "HW_HEADSUP_EVENT=stop"), "timeout": 5},
    ],
}

AGY_GROUP = "hollywool-chat-assist"
AGY_HOOKS: dict[str, list[dict]] = {
    "PreInvocation": [
        {"type": "command", "command": _fail_open_cmd(ENHANCER_REL, "HW_HOOK_FORMAT=antigravity", agy=True), "timeout": 20},
        {"type": "command", "command": _fail_open_cmd(HEADSUP_REL, "HW_HOOK_FORMAT=antigravity HW_HEADSUP_EVENT=pre_invocation", agy=True), "timeout": 5},
    ],
    "Stop": [
        {"type": "command", "command": _fail_open_cmd(HEADSUP_REL, "HW_HOOK_FORMAT=antigravity HW_HEADSUP_EVENT=stop", agy=True), "timeout": 5},
    ],
}


_LEGACY_ENHANCER = '"$HOME/.config/hollywool-agents/home/hooks/prompt_enhancer_hook.py"'
_LEGACY_HEADSUP = '"$HOME/.config/hollywool-agents/home/hooks/chat_headsup_hook.py"'
_MANAGED_COMMANDS: frozenset[str] = frozenset({
    *(h["command"] for items in CODEX_HOOKS.values() for h in items),
    *(h["command"] for items in AGY_HOOKS.values() for h in items),
    f"python3 {_LEGACY_ENHANCER}",
    f"HW_HEADSUP_EVENT=prompt python3 {_LEGACY_HEADSUP}",
    f"HW_HEADSUP_EVENT=post_tool python3 {_LEGACY_HEADSUP}",
    f"HW_HEADSUP_EVENT=stop python3 {_LEGACY_HEADSUP}",
    f"HW_HOOK_FORMAT=antigravity python3 {_LEGACY_ENHANCER}",
    f"HW_HOOK_FORMAT=antigravity HW_HEADSUP_EVENT=pre_invocation python3 {_LEGACY_HEADSUP}",
    f"HW_HOOK_FORMAT=antigravity HW_HEADSUP_EVENT=stop python3 {_LEGACY_HEADSUP}",
})


def _is_managed(cmd: object) -> bool:
    return isinstance(cmd, str) and cmd in _MANAGED_COMMANDS


def codex_target(home: Path) -> Path:
    return home / ".codex" / "hooks.json"


def agy_target(home: Path) -> Path:
    return home / ".gemini" / "config" / "hooks.json"


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8") or "{}")


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    orig_mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, orig_mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def wire_codex(path: Path, restore: bool = False) -> str:
    data = _load(path)
    hooks = data.setdefault("hooks", {})
    changed = False
    for event, desired in CODEX_HOOKS.items():
        groups = hooks.setdefault(event, [])
        desired_cmds = [h["command"] for h in desired]
        if restore:
            new_groups = []
            for g in groups:
                items = g.get("hooks") or []
                kept = [h for h in items if not (isinstance(h, dict) and _is_managed(h.get("command")))]
                if len(kept) != len(items):
                    changed = True
                if kept:
                    new_groups.append({**g, "hooks": kept})
            if changed:
                hooks[event] = new_groups
        else:
            existing_managed = [
                h.get("command")
                for g in groups
                for h in (g.get("hooks") or [])
                if isinstance(h, dict) and _is_managed(h.get("command"))
            ]
            if existing_managed == desired_cmds:
                continue
            # Снимаем устаревшие наши записи, сохраняя чужие хуки в тех же группах
            new_groups = []
            for g in groups:
                items = g.get("hooks") or []
                kept = [h for h in items if not (isinstance(h, dict) and _is_managed(h.get("command")))]
                if kept:
                    new_groups.append({**g, "hooks": kept})
            new_groups.append({"hooks": [dict(h) for h in desired]})
            hooks[event] = new_groups
            changed = True
    if not changed:
        return "нет записи" if restore else "уже есть"
    _save(path, data)
    return "снято" if restore else "поставлено"


def wire_agy(path: Path, restore: bool = False) -> str:
    data = _load(path)
    group = data.get(AGY_GROUP) if isinstance(data.get(AGY_GROUP), dict) else {}
    changed = False
    if restore:
        if not group:
            return "нет записи"
        new_group: dict[str, list[dict]] = {}
        for ev, items in group.items():
            if not isinstance(items, list):
                new_group[ev] = items
                continue
            kept = [h for h in items if not (isinstance(h, dict) and _is_managed(h.get("command")))]
            if len(kept) != len(items):
                changed = True
            if kept:
                new_group[ev] = kept
        if not changed:
            return "нет записи"
        if new_group:
            data[AGY_GROUP] = new_group
        else:
            del data[AGY_GROUP]
        _save(path, data)
        return "снято"

    new_group = {ev: list(items) if isinstance(items, list) else items for ev, items in group.items()}
    for ev, desired in AGY_HOOKS.items():
        items = new_group.get(ev) if isinstance(new_group.get(ev), list) else []
        existing_managed = [h.get("command") for h in items if isinstance(h, dict) and _is_managed(h.get("command"))]
        desired_cmds = [h["command"] for h in desired]
        if existing_managed == desired_cmds:
            continue
        foreign = [h for h in items if not (isinstance(h, dict) and _is_managed(h.get("command")))]
        new_group[ev] = foreign + [dict(h) for h in desired]
        changed = True
    if not changed:
        return "уже есть"
    data[AGY_GROUP] = new_group
    _save(path, data)
    return "поставлено"


def main() -> int:
    ap = argparse.ArgumentParser(description="Подключение prompt-enhancer (++) и chat-headsup в Codex и AGY")
    ap.add_argument("--restore", action="store_true", help="снять записи установщика")
    ap.add_argument("--home", type=Path, default=Path.home(), help="домашний каталог (для тестов)")
    args = ap.parse_args()
    c_res = wire_codex(codex_target(args.home), restore=args.restore)
    a_res = wire_agy(agy_target(args.home), restore=args.restore)
    print(f"codex ({codex_target(args.home)}): {c_res}")
    print(f"agy   ({agy_target(args.home)}): {a_res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
