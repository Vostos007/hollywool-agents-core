#!/usr/bin/env python3
"""Идемпотентный установщик дневного запретного хука тяжёлых тестов для Claude, Codex и AGY.

Подключает `hooks/block_heavy_tests_daytime.py` в:
- Claude Code: `~/.claude/settings.json` (`hooks.PreToolUse`, matcher `Bash`)
- Codex:       `~/.codex/hooks.json` (`hooks.PreToolUse`)
- AGY:         `~/.gemini/config/hooks.json` (`hollywool-guards.PreToolUse`, matcher `*`)

Чужие хуки не трогает (удаляет/обновляет только точные команды этого установщика).
Атомарная запись через `mkstemp` + `fchmod` + `os.replace`. Поддерживает `--restore` и `--home`.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

AGENTS_LINK = "$HOME/.config/hollywool-agents/home"
AGY_GROUP = "hollywool-guards"
HOOK_REL = "hooks/block_heavy_tests_daytime.py"


def _cmd(agy: bool = False, *, legacy: bool = False) -> str:
    env_prefix = "HW_HOOK_FORMAT=antigravity " if agy else ""
    # Скрипта нет (песочница ревью hw-run не видит ~/.config): AGY должен получить явное
    # решение. agy 1.5.28 считает ответ `{}` без decision отказом и отклонял КАЖДЫЙ инструмент
    # ревьюера (job-20261211T004151-ca4203, проба 11.12). legacy — прежняя команда для замены.
    fallback_json = "{}" if legacy else '{\\"decision\\":\\"allow\\"}'
    fallback_out = f'printf "%s\\n" "{fallback_json}"; ' if agy else ""
    return (
        f'{env_prefix}sh -c \'f="$1"; [ -f "$f" ] || {{ {fallback_out}exit 0; }}; '
        f'exec python3 "$f"\' hw-hook "{AGENTS_LINK}/{HOOK_REL}"'
    )


CLAUDE_CODEX_CMD = _cmd(agy=False)
AGY_CMD = _cmd(agy=True)
LEGACY_AGY_CMD = _cmd(agy=True, legacy=True)
_MANAGED_COMMANDS = frozenset({CLAUDE_CODEX_CMD, AGY_CMD, LEGACY_AGY_CMD})


def _is_managed(cmd: object) -> bool:
    return isinstance(cmd, str) and cmd in _MANAGED_COMMANDS


def _load(path: Path) -> dict:
    if not path.is_file():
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


def _wire_pretool_list(path: Path, *, matcher: str | None, restore: bool) -> str:
    data = _load(path)
    hooks = data.setdefault("hooks", {})
    groups = hooks.setdefault("PreToolUse", [])
    desired = {"type": "command", "command": CLAUDE_CODEX_CMD, "timeout": 5}
    changed = False

    if restore:
        new_groups = []
        for g in groups:
            if not isinstance(g, dict):
                new_groups.append(g)
                continue
            items = g.get("hooks") or []
            kept = [h for h in items if not (isinstance(h, dict) and _is_managed(h.get("command")))]
            removed_here = len(kept) != len(items)
            if removed_here:
                changed = True
            if kept or not removed_here:
                new_groups.append({**g, "hooks": kept} if removed_here else g)
        if changed:
            hooks["PreToolUse"] = new_groups
            _save(path, data)
            return "снято"
        return "нет записи"

    already = any(
        isinstance(g, dict)
        and (matcher is None or g.get("matcher") == matcher)
        and any(isinstance(h, dict) and h.get("command") == CLAUDE_CODEX_CMD for h in (g.get("hooks") or []))
        for g in groups
    )
    if already:
        return "уже стоит"

    target_group = None
    if matcher is not None:
        for g in groups:
            if isinstance(g, dict) and g.get("matcher") == matcher:
                target_group = g
                break
    elif groups and isinstance(groups[0], dict) and "matcher" not in groups[0]:
        target_group = groups[0]

    if target_group is not None:
        target_group.setdefault("hooks", []).append(desired)
    else:
        entry: dict = {"hooks": [desired]}
        if matcher is not None:
            entry["matcher"] = matcher
        groups.append(entry)
    _save(path, data)
    return "поставлено"


def wire_claude(path: Path, restore: bool = False) -> str:
    return _wire_pretool_list(path, matcher="Bash", restore=restore)


def wire_codex(path: Path, restore: bool = False) -> str:
    return _wire_pretool_list(path, matcher=None, restore=restore)


def wire_agy(path: Path, restore: bool = False) -> str:
    data = _load(path)
    desired = {"type": "command", "command": AGY_CMD, "timeout": 5}
    if restore:
        grp = data.get(AGY_GROUP)
        if not isinstance(grp, dict) or not isinstance(grp.get("PreToolUse"), list):
            return "нет записи"
        changed = False
        new_groups = []
        for g in grp["PreToolUse"]:
            if not isinstance(g, dict):
                new_groups.append(g)
                continue
            items = g.get("hooks") or []
            kept = [h for h in items if not (isinstance(h, dict) and _is_managed(h.get("command")))]
            removed_here = len(kept) != len(items)
            if removed_here:
                changed = True
            if kept or not removed_here:
                new_groups.append({**g, "hooks": kept} if removed_here else g)
        if not changed:
            return "нет записи"
        if new_groups:
            grp["PreToolUse"] = new_groups
        else:
            grp.pop("PreToolUse", None)
        if not grp:
            data.pop(AGY_GROUP, None)
        _save(path, data)
        return "снято"

    grp = data.setdefault(AGY_GROUP, {})
    groups = grp.setdefault("PreToolUse", [])
    upgraded = False
    for g in groups:  # прежняя запись с ответом `{}` заменяется на месте
        for h in (g.get("hooks") or []) if isinstance(g, dict) else []:
            if isinstance(h, dict) and h.get("command") == LEGACY_AGY_CMD:
                h["command"] = AGY_CMD
                upgraded = True
    if upgraded:
        _save(path, data)
        return "обновлено"
    already = any(
        isinstance(g, dict)
        and any(isinstance(h, dict) and h.get("command") == AGY_CMD for h in (g.get("hooks") or []))
        for g in groups
    )
    if already:
        return "уже стоит"
    target = next((g for g in groups if isinstance(g, dict) and g.get("matcher") == "*"), None)
    if target is not None:
        target.setdefault("hooks", []).append(desired)
    else:
        groups.append({"matcher": "*", "hooks": [desired]})
    _save(path, data)
    return "поставлено"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Установить/снять дневной запретный хук тяжёлых тестов.")
    ap.add_argument("--restore", action="store_true", help="Снять только хуки этого установщика.")
    ap.add_argument("--home", type=Path, default=Path.home(), help="Домашний каталог.")
    args = ap.parse_args(argv)

    claude_path = args.home / ".claude" / "settings.json"
    codex_path = args.home / ".codex" / "hooks.json"
    agy_path = args.home / ".gemini" / "config" / "hooks.json"

    print(f"claude ({claude_path}): {wire_claude(claude_path, restore=args.restore)}")
    print(f"codex  ({codex_path}): {wire_codex(codex_path, restore=args.restore)}")
    print(f"agy    ({agy_path}): {wire_agy(agy_path, restore=args.restore)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
